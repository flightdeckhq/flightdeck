"""What the sensor logs about a fault it caught: what it failed to do, the
exception's class and the place in the sensor, never the exception's text or
a traceback, which can quote the caller's content (ARCHITECTURE.md, the
sensor's design principles).

One test reads the package's source, so that a new logging call that is given
an exception fails here; the others make one place of every kind fail, with
the caller's content in the exception and in what the sensor was given.
"""

from __future__ import annotations

import ast
import json
import logging
import re
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

import flightdeck_sensor
from flightdeck_sensor.core import faults, import_hook
from flightdeck_sensor.core.exceptions import DirectiveError
from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.core.types import (
    Directive,
    DirectiveAction,
    EventType,
    SubagentMessage,
)
from flightdeck_sensor.interceptor import base, crewai, google_adk, langgraph, llama_index, mcp
from flightdeck_sensor.interceptor import openai_agents as agents
from flightdeck_sensor.providers.anthropic import AnthropicProvider
from flightdeck_sensor.providers.google import GoogleProvider
from flightdeck_sensor.providers.google_interactions import InteractionsProvider
from flightdeck_sensor.providers.litellm import (
    LitellmProvider,
    LitellmResponsesProvider,
    LitellmTextCompletionProvider,
)
from flightdeck_sensor.providers.openai import OpenAIProvider
from flightdeck_sensor.transport import retry
from flightdeck_sensor.transport.body_limit import serialize_event
from flightdeck_sensor.transport.client import ControlPlaneClient, EventQueue
from tests.unit.test_one_shot_iterables import _session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

PACKAGE = Path(flightdeck_sensor.__file__).parent

# In a fault's text, and in the content the failing code was given.
FAULT_TEXT = "SECRET-IN-THE-FAULT-51c7"
CONTENT = "SECRET-IN-THE-CONTENT-a90e"

both_captures = pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])

# ``Failed to post post_call (RuntimeError at interceptor/base.py:1045)``
_FAULT_LINE = re.compile(
    r"Failed to .+ \((?P<fault>\w+(?: \d{3})?)(?P<place> at (?P<file>[\w/]+\.py):\d+)?\)"
)


def without_place(line: str) -> str:
    """A fault's line without its place, which must name a file of the
    package."""
    found = _FAULT_LINE.fullmatch(line)
    assert found, line
    assert found["file"], line
    assert (PACKAGE / found["file"]).is_file(), line
    return line.replace(found["place"], "")


# ----- the source ----------------------------------------------------------------

# The logging calls that may be given an exception: (file, function) -> why.
MAY_QUOTE_AN_EXCEPTION = {
    ("transport/client.py", "_do_request"): "the status of an HTTP answer, a number",
    ("transport/client.py", "_handle_unavailable"): "the connection's error: why the server "
    "cannot be reached. Raised by the socket, TLS or urllib, before any answer",
    ("transport/retry.py", "with_retry"): "the same connection error, of an attempt tried again",
}

# The places that take an exception's text at all: (file, function) -> where
# it goes. None is a log.
TAKES_THE_TEXT = {
    ("core/errors.py", "_extract_message_hint"): "read for a known phrase",
    ("core/errors.py", "_redacted_message"): "an llm_error, with capture on",
    ("core/session.py", "subagent_error"): "a child's session_end, with capture on",
    ("interceptor/base.py", "_pickling_error"): "raised to the SDK as the iterator raises it",
    ("interceptor/base.py", "_storable_text"): "an llm_error, with capture on, credentials out",
    ("interceptor/mcp.py", "_classify_mcp_error"): "an MCP event's error, with capture on",
    ("transport/client.py", "_do_request"): "a number; its line is in the list above",
    ("transport/retry.py", "connection_error"): "two lines in the list above, and the "
    "DirectiveError of the halt policy",
    ("transport/retry.py", "with_retry"): "its line is in the list above",
}

_LOG_METHODS = {
    "debug", "info", "warning", "warn", "error", "critical", "exception", "log",
}  # fmt: skip


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _is_exception(annotation: ast.expr | None) -> bool:
    return annotation is not None and bool(
        re.search(r"\b\w*(Exception|Error)\b", ast.unparse(annotation))
    )


def _functions(tree: ast.Module) -> Iterator[tuple[str, list[ast.AST]]]:
    """The module's own code, then each function with the nodes of its body,
    a nested function's included."""
    inside: set[ast.AST] = set()
    functions = [
        n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    for function in functions:
        inside.update(ast.walk(function))
    yield "<module>", [n for n in ast.walk(tree) if n not in inside]
    for function in functions:
        yield function.name, list(ast.walk(function))


def _exceptions_in(nodes: list[ast.AST]) -> set[str]:
    """The names a function has an exception under, or something made of one."""
    found: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.ExceptHandler) and node.name:
            found.add(node.name)
        if isinstance(node, ast.arg) and _is_exception(node.annotation):
            found.add(node.arg)
    while True:
        before = len(found)
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value:
                source = ast.unparse(node.value)
                if _names(node.value) & found or re.search(
                    r"\.exception\(\)|exc_info\(\)|format_exc|traceback\.", source
                ):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    found.update(*(_names(target) for target in targets))
        if len(found) == before:
            return found


def _logging_calls(nodes: list[ast.AST]) -> Iterator[ast.Call]:
    aliases = {
        target.id
        for node in nodes
        if isinstance(node, ast.Assign)
        and re.search(r"\blog(ger)?\b|_log\b", ast.unparse(node.value))
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            (
                isinstance(func, ast.Attribute)
                and func.attr in _LOG_METHODS
                and "log" in ast.unparse(func.value).lower()
            )
            or (
                isinstance(func, ast.Name)
                and func.id in aliases | {"print", "log_fault", "log_warning"}
            )
            or ast.unparse(func) == "warnings.warn"
        ):
            yield node


def quotes_an_exception(source: str) -> set[tuple[str, int]]:
    """The logging calls of ``source`` that are given an exception, a
    traceback or something made of one: the function and the line."""
    found: dict[int, str] = {}
    for name, nodes in _functions(ast.parse(source)):
        exceptions = _exceptions_in(nodes)
        for call in _logging_calls(nodes):
            given: list[ast.AST] = [*call.args, *(k.value for k in call.keywords)]
            if isinstance(call.func, ast.Name) and call.func.id == "log_fault":
                # What it failed to do is the sensor's words; the exception
                # itself is the helper's to read.
                given = call.args[1:2]
            keywords = {k.arg for k in call.keywords}
            if (
                keywords & {"exc_info", "stack_info"}
                or (isinstance(call.func, ast.Attribute) and call.func.attr == "exception")
                or any(_names(value) & exceptions for value in given)
                or re.search(r"traceback\.|exc_info\(|format_exc", ast.unparse(call))
            ):
                found[call.lineno] = name  # the innermost function comes last
    return {(name, line) for line, name in found.items()}


def takes_the_text(source: str) -> set[tuple[str, int]]:
    """Where ``source`` turns an exception into text: the function and the
    line."""
    found: dict[int, str] = {}
    for name, nodes in _functions(ast.parse(source)):
        caught = {n.name for n in nodes if isinstance(n, ast.ExceptHandler) and n.name} | {
            n.arg for n in nodes if isinstance(n, ast.arg) and _is_exception(n.annotation)
        }
        for node in nodes:
            text: ast.AST | None = None
            if isinstance(node, ast.Call) and ast.unparse(node.func) in {"str", "repr", "format"}:
                text = node
            if isinstance(node, ast.FormattedValue):
                text = node.value
            if text is not None and any(
                isinstance(n, ast.Name) and n.id in caught
                for n in ast.walk(text)
                if not _only_its_class(text)
            ):
                found[node.lineno] = name
    return {(name, line) for line, name in found.items()}


def _only_its_class(text: ast.AST) -> bool:
    return ast.unparse(text).startswith("type(")


def _in_the_package(
    scan: Callable[[str], set[tuple[str, int]]],
) -> dict[tuple[str, str], list[int]]:
    found: dict[tuple[str, str], list[int]] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        file = path.relative_to(PACKAGE).as_posix()
        if file == "core/faults.py":
            continue
        for function, line in scan(path.read_text(encoding="utf-8")):
            found.setdefault((file, function), []).append(line)
    return found


def test_no_logging_call_is_given_an_exception() -> None:
    """Write the line with ``log_fault`` (core/faults.py). A place in the list
    above that needs its reason no longer has to leave it."""
    found = _in_the_package(quotes_an_exception)
    assert {k: v for k, v in found.items() if k not in MAY_QUOTE_AN_EXCEPTION} == {}
    assert MAY_QUOTE_AN_EXCEPTION.keys() - found.keys() == set()


def test_the_text_of_an_exception_is_taken_only_where_it_does_not_reach_a_log() -> None:
    found = _in_the_package(takes_the_text)
    assert {k: v for k, v in found.items() if k not in TAKES_THE_TEXT} == {}
    assert TAKES_THE_TEXT.keys() - found.keys() == set()


@pytest.mark.parametrize(
    "line",
    [
        '_log.debug("x", exc_info=True)',
        '_log.exception("x")',
        '_log.warning("x: %s", exc)',
        '_log.warning(f"x: {exc}")',
        '_log.warning("x (%s)", type(exc).__name__)',
        '_log.warning("x: %s", exc.args[0])',
        'text = str(exc)\n        _log.info("x: %s", text)',
        "_log.debug(traceback.format_exc())",
        'say = _log.warning\n        say("x: %s", exc)',
        "warnings.warn(str(exc))",
        'log_fault(_log, f"read {exc}", exc)',
        'log_warning(_log, f"x: {exc}")',
    ],
)
def test_the_scan_sees_a_logging_call_that_is_given_an_exception(line: str) -> None:
    source = f"def f():\n    try:\n        g()\n    except ValueError as exc:\n        {line}\n"
    assert {name for name, _line in quotes_an_exception(source)} == {"f"}


def test_the_scan_lets_the_helper_and_a_line_without_the_exception_pass() -> None:
    source = (
        "def f():\n    try:\n        g()\n    except ValueError as exc:\n"
        '        log_fault(_log, "read it", exc, level=logging.DEBUG)\n'
        '        _log.warning("nothing was read")\n'
    )
    assert quotes_an_exception(source) == set()


# ----- the line --------------------------------------------------------------------


class _Fault(Exception):
    """A fault whose text quotes content."""

    def __init__(self) -> None:
        super().__init__(FAULT_TEXT)


def _raising(*_args: Any, **_kwargs: Any) -> Any:
    raise _Fault


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What the sensor logged, once it is known to hold neither marker, in
    any form a handler could write."""
    records = [r for r in caplog.records if r.name.startswith("flightdeck_sensor")]
    for record in records:
        assert record.exc_info is None
        assert record.exc_text is None
        assert record.stack_info is None
        for text in (record.getMessage(), repr(record.args), str(record.msg)):
            assert FAULT_TEXT not in text
            assert CONTENT not in text
    assert FAULT_TEXT not in caplog.text
    assert CONTENT not in caplog.text
    return [r.getMessage() for r in records]


@pytest.fixture(autouse=True)
def _every_level(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="flightdeck_sensor")


_log = logging.getLogger("flightdeck_sensor.test")


def test_the_line_names_the_innermost_frame_of_the_sensors_own(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fault the sensor's code raises is placed there; one raised by code
    the sensor calls (an SDK, the caller's iterator) is placed at that call."""
    try:
        base.GuardedStream._require_stream(types.SimpleNamespace(_stream=None, _open_error=None))  # type: ignore[arg-type]
    except RuntimeError as exc:
        log_fault(_log, "read a stream", exc)
    try:
        base._snapshot(_Hostile(), 0, None)
        base.drain_deferred_settles(_Hostile())  # type: ignore[arg-type]
    except _Fault as exc:
        log_fault(_log, "settle", exc, level=logging.DEBUG)
    own, called = _lines(caplog)
    source = (PACKAGE / "interceptor/base.py").read_text().splitlines()
    for line, code in ((own, "raise RuntimeError("), (called, "queued_stream_settles")):
        place = re.search(r" at interceptor/base\.py:(\d+)\)$", line)
        assert place, line
        assert code in source[int(place[1]) - 1]
    assert [r.levelname for r in caplog.records] == ["WARNING", "DEBUG"]
    # The record points at the code that logged it, not at the helper.
    assert {r.pathname for r in caplog.records} == {__file__}


def test_a_fault_that_never_passed_through_the_sensor_has_no_place(
    caplog: pytest.LogCaptureFixture,
) -> None:
    try:
        _raising()
    except _Fault as exc:
        log_fault(_log, "read it", exc)
    log_fault(_log, "read it", _Fault())
    assert _lines(caplog) == ["Failed to read it (_Fault)"] * 2
    assert [r.levelname for r in caplog.records] == ["WARNING", "DEBUG"]


def test_a_logger_that_fails_does_not_reach_the_code_that_is_failing_open() -> None:
    broken = MagicMock(spec=logging.Logger)
    broken.name = "flightdeck_sensor.test"
    broken.log.side_effect = _Fault()
    log_fault(broken, "read it", ValueError("x"))
    assert broken.log.called


# ----- a line that comes again ---------------------------------------------------------


class _Clock:
    """The clock the memory of lines reads, moved by hand."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1_000.0
        monkeypatch.setattr(faults, "time", types.SimpleNamespace(monotonic=lambda: self.now))


def _raised(kind: type[Exception]) -> Exception:
    """An exception raised here, outside the package: it has no place."""
    try:
        raise kind(FAULT_TEXT)
    except Exception as exc:
        return exc


def _raised_in(function: Callable[[Any], Any]) -> Exception:
    """An exception ``function``, of the package, meets in what it is given."""
    try:
        function(_Hostile())
    except Exception as exc:
        return exc
    raise AssertionError


def _levels(caplog: pytest.LogCaptureFixture) -> list[str]:
    levels = [r.levelname for r in caplog.records]
    _lines(caplog)
    caplog.clear()
    return levels


def test_a_line_that_comes_again_is_a_warning_once_and_then_now_and_again_with_a_count(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fault that comes from a shape comes again on every call."""
    clock = _Clock(monkeypatch)
    for _ in range(51):
        clock.now += 1
        log_fault(_log, "read it", ValueError(FAULT_TEXT))
    assert _levels(caplog) == ["WARNING", *["DEBUG"] * 50]
    clock.now += faults._REMIND_AFTER_SECS
    for _ in range(3):
        log_fault(_log, "read it", ValueError(FAULT_TEXT))
    line = "Failed to read it (ValueError)"
    assert _lines(caplog) == [
        f"{line} [and 50 more since the last warning, logged at debug level]",
        line,
        line,
    ]
    assert _levels(caplog) == ["WARNING", "DEBUG", "DEBUG"]
    # The interval runs from the last warning, not from the first.
    clock.now += faults._REMIND_AFTER_SECS - 1
    log_fault(_log, "read it", ValueError(FAULT_TEXT))
    assert _levels(caplog) == ["DEBUG"]
    clock.now += 1
    log_fault(_log, "read it", ValueError(FAULT_TEXT))
    assert _lines(caplog) == [f"{line} [and 3 more since the last warning, logged at debug level]"]
    # One that did not come in between has no count.
    caplog.clear()
    clock.now += faults._REMIND_AFTER_SECS
    log_fault(_log, "read it", ValueError(FAULT_TEXT))
    assert _lines(caplog) == [line]


def test_faults_that_differ_do_not_hide_each_other(caplog: pytest.LogCaptureFixture) -> None:
    """In the words, the class, the place or the logger."""
    other = logging.getLogger("flightdeck_sensor.test.other")
    for _ in range(2):
        log_fault(_log, "read it", _raised(ValueError))
        log_fault(_log, "read another", _raised(ValueError))
        log_fault(_log, "read it", _raised(TypeError))
        log_fault(_log, "read it", _raised_in(base.drain_deferred_settles))
        log_fault(_log, "read it", _raised_in(base.settle_open_guards))
        log_fault(other, "read it", _raised(ValueError))
    assert _levels(caplog) == [*["WARNING"] * 6, *["DEBUG"] * 6]


def test_a_debug_line_is_none_the_memory_keeps(caplog: pytest.LogCaptureFixture) -> None:
    for _ in range(3):
        log_fault(_log, "read it", ValueError(), level=logging.DEBUG)
    assert faults._remembered == {}
    assert _levels(caplog) == ["DEBUG"] * 3


def test_the_memory_of_lines_is_bounded_and_forgets_the_oldest_warning(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    log_fault(_log, "read tool first", ValueError())
    for n in range(faults._MAX_REMEMBERED - 1):
        clock.now += 1
        log_fault(_log, f"read tool {n}", ValueError())
    # The first is a warning again, and so no longer the oldest.
    clock.now += faults._REMIND_AFTER_SECS
    log_fault(_log, "read tool first", ValueError())
    for n in range(3 * faults._MAX_REMEMBERED):
        clock.now += 1
        if n == 1:
            assert (_log.name, "Failed to read tool 0 (ValueError)") not in faults._remembered
            assert (_log.name, "Failed to read tool first (ValueError)") in faults._remembered
        log_fault(_log, f"read one more {n}", ValueError())
        assert len(faults._remembered) <= faults._MAX_REMEMBERED
    caplog.clear()
    log_fault(_log, "read tool 0", ValueError())
    assert _levels(caplog) == ["WARNING"]


def test_threads_show_a_line_once_and_count_every_other(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    threads, each = 8, 200

    def together() -> None:
        ready = threading.Barrier(threads)

        def log_them() -> None:
            ready.wait()
            for _ in range(each):
                log_fault(_log, "read it", ValueError())

        started = [threading.Thread(target=log_them) for _ in range(threads)]
        for thread in started:
            thread.start()
        for thread in started:
            thread.join()

    together()
    assert _levels(caplog).count("WARNING") == 1
    clock.now += faults._REMIND_AFTER_SECS
    together()
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert f"[and {threads * each - 1} more since" in warning


def test_a_line_logged_in_the_middle_of_another_waits_for_nothing(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal can run the application's code, and with it the sensor, while
    the same thread is in here."""
    left = [2]

    def interrupted() -> float:
        if left[0]:
            left[0] -= 1
            log_fault(_log, "read it", ValueError())
        return 1.0

    monkeypatch.setattr(faults, "time", types.SimpleNamespace(monotonic=interrupted))
    log_fault(_log, "read it", ValueError())
    assert sorted(_levels(caplog)) == ["DEBUG", "DEBUG", "WARNING"]


def test_a_memory_that_fails_costs_no_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(faults, "_times_not_shown", _raising)
    log_fault(_log, "read it", ValueError())
    assert _levels(caplog) == ["WARNING"]


def test_an_http_answer_is_named_by_its_status_and_not_by_its_words(
    caplog: pytest.LogCaptureFixture,
) -> None:
    for status in (401, 500):
        log_fault(_log, "ask", urllib.error.HTTPError("http://x", status, FAULT_TEXT, None, None))  # type: ignore[arg-type]
    assert _lines(caplog) == ["Failed to ask (HTTPError 401)", "Failed to ask (HTTPError 500)"]
    assert _levels(caplog) == ["WARNING", "WARNING"]


LOST = "the event is lost and calls go on unreported"


@pytest.mark.parametrize("answer", ["none", "a 503"])
def test_a_control_plane_that_stays_out_of_reach_warns_now_and_again(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    def failing(*_args: Any, **_kwargs: Any) -> Any:
        if answer == "none":
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        raise urllib.error.HTTPError("http://127.0.0.1:9", 503, FAULT_TEXT, None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", failing)
    monkeypatch.setattr(retry.time, "sleep", lambda _secs: None)
    client = ControlPlaneClient("http://127.0.0.1:9", "tok")
    for _ in range(100):
        client.post_event({"event_type": "post_call"})
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    why = "<urlopen error [Errno 111] Connection refused>" if answer == "none" else "HTTP 503"
    assert said == [
        f"Transient failure (attempt 1/2), retrying in 0.2s: {why}",
        f"Control plane unreachable (policy=continue); {LOST}: {why}",
    ]
    _lines(caplog)


def test_under_halt_the_log_says_that_the_server_is_out_of_reach(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the process runs, the DirectiveError is raised on the thread that
    sends the events, and the line about it names the class alone."""

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.setattr(urllib.request, "urlopen", failing)
    monkeypatch.setattr(retry.time, "sleep", lambda _secs: None)
    client = ControlPlaneClient("http://127.0.0.1:9", "tok", unavailable_policy="halt")
    for _ in range(3):
        with pytest.raises(DirectiveError, match="Control plane unreachable: <urlopen error"):
            client.post_event({"event_type": "post_call"})
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    why = "<urlopen error [Errno 111] Connection refused>"
    assert said[1:] == [f"Control plane unreachable (policy=halt); the event is lost: {why}"]


@pytest.mark.parametrize("answer", ["none", "a 401"])
def test_every_session_says_what_it_cannot_reach(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """Somebody who corrects the address and calls init() again learns that it
    is still wrong: silence is what a working server looks like."""

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        if answer == "none":
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        raise urllib.error.HTTPError("http://127.0.0.1:9", 401, FAULT_TEXT, None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", failing)
    monkeypatch.setattr(retry.time, "sleep", lambda _secs: None)
    said = []
    for port in (9, 9, 19):
        flightdeck_sensor.init(server=f"http://127.0.0.1:{port}/ingest", token="tok", quiet=True)
        flightdeck_sensor.teardown()
        said.append([r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING])
        _lines(caplog)
        caplog.clear()
    assert any("the token policy; none is in force" in line for line in said[0])
    assert any(" MCP policy; MCP calls are not checked" in line for line in said[0])
    refused = "Control plane unreachable" if answer == "none" else "Control plane returned HTTP 401"
    assert any(refused in line for line in said[0])
    assert said == [said[0]] * 3


# ----- a place of every kind ---------------------------------------------------------


class _Hostile:
    """An object of the caller's or of an SDK's that fails however it is
    read, quoting content."""

    def __getattr__(self, name: str) -> Any:
        raise _Fault

    __str__ = __repr__ = __iter__ = __len__ = _raising  # type: ignore[assignment]


class _HostileDict(dict):  # type: ignore[type-arg]
    """A dict whose items cannot be read, by the error json gives a value it
    refuses."""

    def items(self) -> Any:
        raise ValueError(FAULT_TEXT)


ADAPTERS: dict[str, Callable[[bool], Any]] = {
    "anthropic": lambda capture: AnthropicProvider(capture_prompts=capture),
    "openai": lambda capture: OpenAIProvider(capture_prompts=capture),
    "litellm": lambda capture: LitellmProvider(capture_prompts=capture),
    "litellm text": lambda capture: LitellmTextCompletionProvider(capture_prompts=capture),
    "litellm responses": lambda capture: LitellmResponsesProvider(capture_prompts=capture),
    "google": lambda capture: GoogleProvider(capture_prompts=capture),
    "interactions": lambda capture: InteractionsProvider(capture_prompts=capture),
}


@both_captures
@pytest.mark.parametrize("name", ADAPTERS)
def test_an_adapter_that_cannot_read_a_call_logs_none_of_it(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, name: str, capture: bool
) -> None:
    provider = ADAPTERS[name](capture)
    monkeypatch.setattr(AnthropicProvider, "_client", MagicMock(messages=_Hostile()))
    kwargs = {
        "model": "m",
        "messages": [{"role": "user", "content": CONTENT, "x": _Hostile()}],
        "input": [CONTENT, _Hostile()],
        "contents": [CONTENT, _Hostile()],
        "prompt": [CONTENT, _Hostile()],
        "tools": [_Hostile()],
    }
    provider.estimate_tokens(kwargs)
    for answer in (_Hostile(), types.SimpleNamespace(choices=[_Hostile()], output=[_Hostile()])):
        provider.extract_content(kwargs, answer, event_type=EventType.POST_CALL)
        provider.extract_tool_invocations(answer)
        provider.extract_response_metadata(answer)
        provider.stream_accumulator(answer, kwargs)
    faults = [line for line in _lines(caplog) if line.startswith("Failed to ")]
    assert faults
    for line in faults:
        without_place(line)


def _adapter_that_fails() -> Any:
    """An adapter whose hooks all fail."""
    provider = MagicMock(spec=OpenAIProvider)
    provider.name, provider.vendor, provider.local = "openai", "openai", False
    provider.inference_scope = None
    provider.estimate_tokens.return_value = (3, "heuristic")
    provider.get_model.return_value = "m"
    provider.extract_usage.return_value = base.TokenUsage(input_tokens=3, output_tokens=2)
    provider.extract_content.return_value = None
    for hook in (
        "text_from_stream_chunk", "usage_from_stream_chunk", "chunk_completes_stream",
        "stop_reason_from_stream_chunk", "call_details_from_stream_chunk", "stream_accumulator",
        "usage_from_finished_stream", "stream_completed", "final_message", "call_details",
        "extract_response_metadata", "extract_tool_invocations", "response_stop_reason",
    ):  # fmt: skip
        getattr(provider, hook).side_effect = _Fault()
    return provider


def _a_call(session: Session, _monkeypatch: pytest.MonkeyPatch) -> None:
    kwargs = {"model": "m", "messages": [{"role": "user", "content": CONTENT}]}
    base.call(lambda **_kw: MagicMock(), kwargs, session, _adapter_that_fails())


def _a_stream(session: Session, _monkeypatch: pytest.MonkeyPatch) -> None:
    class Chunks:
        """An SDK stream whose close fails too."""

        def __iter__(self) -> Any:
            return iter([CONTENT, CONTENT])

        close = _raising

    kwargs = {"model": "m", "messages": [{"role": "user", "content": CONTENT}], "stream": True}
    guard = base.call_stream(
        lambda **_kw: Chunks(), kwargs, session, _adapter_that_fails(), hide_chunk=_raising
    )
    assert list(guard.open()) == [CONTENT, CONTENT]
    guard.close()


def _a_dropped_stream(session: Session, _monkeypatch: pytest.MonkeyPatch) -> None:
    session.queued_stream_settles.append(_raising)
    base.drain_deferred_settles(session)


def _the_policies(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.URLError(FAULT_TEXT)

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    session._preflight_policy()
    session._preflight_mcp_policy()


def _a_child_message(session: Session, _monkeypatch: pytest.MonkeyPatch) -> None:
    message = SubagentMessage(body={"text": CONTENT, "x": _HostileDict(a=1)}, captured_at="now")
    session._route_subagent_message(message, "incoming")
    # With capture off the message is not read at all.
    log_fault(_log, "read it", ValueError(FAULT_TEXT))


def _a_hand_off(session: Session, _monkeypatch: pytest.MonkeyPatch) -> None:
    session.client.post_event.side_effect = _Fault()  # type: ignore[attr-defined]
    session.emit_agent_handoff(from_agent="a", to_agent="b")


def _a_custom_directive(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(_ctx: Any, **_params: Any) -> Any:
        raise _Fault

    registered = types.SimpleNamespace(fingerprint="f", handler=handler)
    monkeypatch.setitem(flightdeck_sensor._directive_registry, "say", registered)
    for payload in (
        {"directive_name": "say", "fingerprint": "f", "parameters": {"text": CONTENT}},
        {"directive_name": [FAULT_TEXT], "fingerprint": CONTENT},
    ):
        session._execute_custom_directive(
            Directive(DirectiveAction.CUSTOM, reason="", grace_period_ms=0, payload=payload)
        )


def _a_posted_event(_session: Session, _monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.side_effect = ValueError(FAULT_TEXT)
    queue = EventQueue(client)
    queue.enqueue({"event_type": "post_call", "content": CONTENT})
    queue.flush()
    queue.close()


def _an_event_json_refuses(_session: Session, _monkeypatch: pytest.MonkeyPatch) -> None:
    for content in ({"messages": _HostileDict(a=CONTENT)}, {"messages": [CONTENT, _Hostile()]}):
        serialize_event({"event_type": f"e{len(content)}", "content": content})
    log_fault(_log, "write it", ValueError(FAULT_TEXT))


def _an_answer_of_the_server(_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    for directive in ({"action": FAULT_TEXT, "reason": CONTENT}, {"action": [FAULT_TEXT, CONTENT]}):
        assert ControlPlaneClient._parse_directive({"directive": directive}) is None

    def answered(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError(FAULT_TEXT)

    monkeypatch.setattr(urllib.request, "urlopen", answered)
    client = ControlPlaneClient("http://127.0.0.1:9", "tok")
    client.sync_directives("flavor", [])
    client.register_directives("flavor", [])
    client.post_heartbeat("session")


def _an_mcp_call(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    kwargs: dict[str, Any] = {
        "sensor_session": session,
        "server_url": "https://mcp.example.com",
        "server_kind": "url",
        "server_name": "m",
        "transport": "http",
        "tool_name": "t",
        "originating_call_context": "call_tool",
    }
    monkeypatch.setattr(session, "send", _raising)
    for decision in ("warn", "block"):
        answer = MagicMock(decision=decision, unreadable=False, policy_id="p", scope="global")
        monkeypatch.setattr(
            session, "mcp_policy", MagicMock(evaluate=lambda *_a, d=answer, **_k: d)
        )
        assert (mcp._enforce_mcp_policy(**kwargs) is None) == (decision == "warn")
    monkeypatch.setattr(session, "mcp_policy", _Hostile())
    assert mcp._enforce_mcp_policy(**kwargs) is None


def _frameworks(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    for emit in (
        "emit_subagent_session_start",
        "emit_subagent_session_end",
        "emit_agent_handoff",
    ):
        monkeypatch.setattr(session, emit, _raising)
    scope = MagicMock()
    node = langgraph._Child(session=session, scope=scope, parent_session_id=None)
    langgraph._start(node, CONTENT)
    langgraph._end(node, CONTENT)
    adk = google_adk._Child(session=session, scope=scope, parent_session_id=None, outer_scope=None)
    google_adk._start(adk, CONTENT)
    google_adk._end(adk, None)
    google_adk._handoff(session, adk, "a", "b")
    agent = agents._Child(None, "s", "a", "n", "r", None, output=CONTENT, has_output=True)
    agents._start_child(session, agent, agents._message(CONTENT), None)
    agents._end_child(session, agent, None)
    member = llama_index._Child(agent_name="a", scope=scope, last_output=CONTENT)
    llama_index._Tracker._emit_end(session, member, state="closed", error=None)


def _crewai(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    class Agent:
        role = "r"

        def execute_task(self, task: Any, context: Any = None, tools: Any = None) -> str:
            return CONTENT

    monkeypatch.setattr(crewai, "_CrewAIAgent", Agent)
    monkeypatch.setattr(crewai, "_CREWAI_AVAILABLE", True)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    monkeypatch.setattr(session, "emit_subagent_session_start", _raising)
    monkeypatch.setattr(session, "emit_subagent_session_end", _raising)
    crewai.patch_crewai_classes(quiet=True)
    try:
        task = types.SimpleNamespace(description=CONTENT, expected_output=CONTENT)
        assert Agent().execute_task(task) == CONTENT
    finally:
        # The wrap also replaces what runs an agent's tools, on CrewAI's own
        # classes.
        crewai.unpatch_crewai_classes()


def _patching(_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(import_hook._callbacks, "an_sdk", _raising)
    import_hook._notify("an_sdk")


# What fails -> how many lines at least say so.
KINDS: dict[str, tuple[Callable[[Any, pytest.MonkeyPatch], None], int]] = {
    "a call": (_a_call, 1),
    "a stream": (_a_stream, 8),
    "a stream the caller dropped": (_a_dropped_stream, 1),
    "the policies": (_the_policies, 3),
    "a child's message": (_a_child_message, 1),
    "a hand-off": (_a_hand_off, 1),
    "a custom directive": (_a_custom_directive, 2),
    "an event's post": (_a_posted_event, 1),
    "an event json refuses": (_an_event_json_refuses, 1),
    "an answer of the server": (_an_answer_of_the_server, 5),
    "an MCP call": (_an_mcp_call, 3),
    "the frameworks": (_frameworks, 8),
    "CrewAI": (_crewai, 2),
    "patching an SDK": (_patching, 1),
}


@both_captures
@pytest.mark.parametrize("kind", KINDS)
def test_no_line_holds_the_text_of_a_fault_or_the_callers_content(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: str, capture: bool
) -> None:
    fail, at_least = KINDS[kind]
    fail(_session(capture=capture), monkeypatch)
    faults = [line for line in _lines(caplog) if _FAULT_LINE.fullmatch(line)]
    assert len(faults) >= at_least, faults


@pytest.mark.parametrize(
    ("status", "said"),
    [(404, []), (401, ["Failed to fetch the token policy; none is in force"])],
)
def test_a_missing_policy_is_no_fault_and_a_refused_one_is(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, status: int, said: list[str]
) -> None:
    """404 is the server's answer when no policy applies."""

    def answered(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.HTTPError("http://127.0.0.1:9", status, FAULT_TEXT, None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", answered)
    _session(capture=False)._preflight_policy()
    assert [line.partition(" (")[0] for line in _lines(caplog)] == said
    assert all(r.levelno == logging.WARNING for r in caplog.records)


def test_a_refused_event_is_named_by_its_status_alone(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise urllib.error.HTTPError("http://127.0.0.1:9", 400, FAULT_TEXT, None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    client = ControlPlaneClient("http://127.0.0.1:9", "tok")
    for _ in range(3):
        client.post_event({"event_type": "post_call", "content": json.dumps(CONTENT)})
    assert _lines(caplog) == ["Control plane returned HTTP 400"] * 3
    # A token that is refused refuses every event.
    assert _levels(caplog) == ["WARNING", "DEBUG", "DEBUG"]
