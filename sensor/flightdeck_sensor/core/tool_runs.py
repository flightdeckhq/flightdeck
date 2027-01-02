"""How a tool the agent's framework runs itself ended, on its ``tool_call``.

A model's response asks for a tool before the tool runs, so the event the
response gives rise to can say neither how long the tool took nor that it
raised. A framework wrap that follows its tools gives each run a
:class:`ToolRuns` and makes it the current one for the run's tasks
(:meth:`ToolRuns.enter`). The interceptor base then offers it the
``tool_call`` of every tool a response asks for (:func:`hold`); it keeps
those of the tools the framework will run, the wrap tells it when one
starts, fails and ends, and the event is sent once, with the outcome.

A call is never lost to the wait: one whose tool has not ended goes out as
the model asked for it, when the wrap flushes or closes the run, or when
the session ends (:meth:`Session.end` and a signal's shutdown close every
run still open).

What a wrap tells a :class:`ToolRuns` it tells from inside the
application's own tool call, so none of it ever raises (:func:`_fail_open`).

It imports no SDK, for the reason :mod:`core.tool_capture` gives.
"""

from __future__ import annotations

import functools
import json
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec

from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.core.tool_capture import REDACTED

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextvars import Token

    from flightdeck_sensor.core.session import Session

_log = logging.getLogger("flightdeck_sensor.core.tool_runs")

_P = ParamSpec("_P")

# The bound on a failed tool's stored error text, in characters: the Claude
# Code plugin's and the Claude Agent SDK interceptor's, so a failure reads
# the same wherever it came from.
MAX_ERROR_CHARS = 1000
# How long a run's close waits for the session's lock, which is held for
# dictionary updates and a queue put, microseconds each: a second is only
# ever used up by a holder that cannot go on before the close returns.
_CLOSE_LOCK_WAIT_SECS = 1.0
# The ``error_type`` of a failed tool: the sensor's taxonomy names failures
# of a model API, and a tool's own exception is none of them.
_ERROR_TYPE = "other"


@dataclass
class _Call:
    """A ``tool_call`` kept until its tool has run."""

    payload: dict[str, Any]
    # When the tool started and ended, on the monotonic clock; None: not yet.
    started: float | None = None
    ended: float | None = None
    ended_at: str | None = None
    error: dict[str, str] | None = None

    def start(self) -> None:
        if self.started is None:
            self.started = time.monotonic()
        self.ended = self.ended_at = self.error = None

    def end(self, error: dict[str, str] | None = None) -> None:
        """Note the tool's end, once: a failure comes before the framework
        says the tool is done."""
        if self.ended is None:
            self.ended, self.ended_at = time.monotonic(), datetime.now(UTC).isoformat()
            self.error = error


def _fail_open(
    method: Callable[Concatenate[ToolRuns, _P], None],
) -> Callable[Concatenate[ToolRuns, _P], None]:
    @functools.wraps(method)
    def guarded(self: ToolRuns, /, *args: _P.args, **kwargs: _P.kwargs) -> None:
        try:
            method(self, *args, **kwargs)
        except Exception as exc:
            log_fault(_log, "follow a tool the framework runs", exc)

    return guarded


class ToolRuns:
    """The tools one run of a framework executes in this process.

    ``runs_tool`` says whether the run will execute the tool of a name a
    response asks for. Tools run in parallel, on tasks or threads, so the
    calls change under the session's lock, which is held for dictionary
    updates only and never while an event is sent.
    """

    def __init__(self, session: Session, runs_tool: Callable[[str], bool]) -> None:
        self.session = session
        self._runs_tool = runs_tool
        self._calls: dict[str, _Call] = {}
        self._closed = False

    def enter(self) -> Token[ToolRuns | None]:
        """Make this the run whose tools the current context's model calls
        ask for, until :meth:`leave` with the returned token."""
        return _CURRENT.set(self)

    @staticmethod
    def leave(token: Token[ToolRuns | None]) -> None:
        _CURRENT.reset(token)

    def hold(self, tool_id: str | None, tool_name: str, payload: dict[str, Any]) -> bool:
        """Keep the ``tool_call`` of a tool this run will execute. False when
        it will not, or the call cannot be told from another one: the caller
        then sends the event."""
        if not tool_id or not self._runs_tool(tool_name):
            return False
        with self.session._lock:
            if self._closed or tool_id in self._calls:
                return False
            self._calls[tool_id] = _Call(payload)
            self.session.open_tool_runs.add(self)
        return True

    @_fail_open
    def started(self, tool_id: str | None) -> None:
        """The tool of a kept call starts now. One the framework runs again
        after a failure has not failed yet, and its time goes on."""
        with self.session._lock:
            call = self._calls.get(tool_id or "")
            if call is not None:
                call.start()

    @_fail_open
    def failed(self, tool_id: str | None, error: BaseException) -> None:
        """The tool of a kept call raised ``error``. Its event goes out when
        the framework is done with the tool (:meth:`finished`), or with the
        run when the exception ends that."""
        block = _error_block(error, capture_prompts=self.session.config.capture_prompts)
        with self.session._lock:
            call = self._calls.get(tool_id or "")
            if call is not None:
                call.end(block)

    @_fail_open
    def returned(self, tool_id: str | None) -> None:
        """The tool of a kept call is done, and the framework not yet with
        the call: what follows is not the tool's time."""
        with self.session._lock:
            call = self._calls.get(tool_id or "")
            if call is not None:
                call.end()

    @_fail_open
    def release(self, tool_id: str | None) -> None:
        """The framework answered a kept call without running its tool: send
        it as the model asked for it."""
        with self.session._lock:
            call = self._calls.pop(tool_id or "", None)
        if call is not None:
            self._send(call)

    @_fail_open
    def finished(self, tool_id: str | None, output: Any = None) -> None:
        """The framework is done with the tool of a kept call: send it, with
        what the tool gave the model."""
        with self.session._lock:
            call = self._calls.pop(tool_id or "", None)
            if call is not None:
                call.end()
        if call is not None:
            self._send(call, output)

    @_fail_open
    def flush(self) -> None:
        """Send every call still kept, as the model asked for it unless its
        tool has failed."""
        with self.session._lock:
            calls = self._take()
        for call in calls:
            self._send(call)

    @_fail_open
    def close(self) -> None:
        """The run is over: keep nothing more, and send what is kept. Left
        to the session's end when the session's lock stays held: a run's
        stream can be closed by the garbage collector, inside a critical
        section of the same thread."""
        lock = self.session._lock
        if not lock.acquire(timeout=_CLOSE_LOCK_WAIT_SECS):
            return
        try:
            self._closed = True
            self.session.open_tool_runs.discard(self)
            calls = self._take()
        finally:
            lock.release()
        for call in calls:
            self._send(call)

    def _take(self) -> list[_Call]:
        calls = list(self._calls.values())
        self._calls.clear()
        return calls

    def _send(self, call: _Call, output: Any = None) -> None:
        payload = call.payload
        try:
            if call.ended_at is not None:
                payload["timestamp"] = call.ended_at
            if call.started is not None and call.ended is not None:
                duration = int((call.ended - call.started) * 1000)
                payload["duration_ms"] = payload["latency_ms"] = duration
            if call.error is not None:
                payload["error"] = call.error
            content = payload.get("content")
            if output is not None and isinstance(content, dict):
                content["tool_output"] = _json_safe(output)
        except Exception as exc:
            log_fault(_log, "say how a tool ended on its tool_call", exc)
        self.session.send(payload)


# The tools of the run the current context works in. A context variable, so
# it follows the run's tasks, and a run nested in a tool has its own.
_CURRENT: ContextVar[ToolRuns | None] = ContextVar("flightdeck_tool_runs", default=None)


def current() -> ToolRuns | None:
    """The run whose tools the current context's model calls ask for."""
    return _CURRENT.get()


def hold(session: Session, tool_id: str | None, tool_name: str, payload: dict[str, Any]) -> bool:
    """Offer the current run a ``tool_call`` a model's response gave rise to.
    True when the run keeps it and will send it. Never raises."""
    runs = current()
    if runs is None or runs.session is not session:
        return False
    try:
        return runs.hold(tool_id, tool_name, payload)
    except Exception as exc:
        log_fault(_log, "keep a tool_call until its tool has run; it is sent without", exc)
        return False


def _error_block(error: BaseException, *, capture_prompts: bool) -> dict[str, str]:
    """A failed tool's ``error``, in the shape every failed ``tool_call``
    has. The text is the tool's own, so it is content, and it can quote a
    credential a model call gave a hosted tool, which is taken out."""
    message = REDACTED
    if capture_prompts:
        from flightdeck_sensor.core.session import SUBAGENT_ERROR_MESSAGE_KEY, subagent_error
        from flightdeck_sensor.interceptor.tool_credentials import earlier_ones_taken_out_of

        try:
            text = subagent_error(error)[SUBAGENT_ERROR_MESSAGE_KEY]
            # Before the cut, which can leave a part of a credential.
            message = text and (earlier_ones_taken_out_of(text) or REDACTED)
        except Exception as exc:
            log_fault(_log, "read the text of a failed tool's error", exc, level=logging.DEBUG)
        if len(message) > MAX_ERROR_CHARS:
            message = f"{message[:MAX_ERROR_CHARS]}…"
    return {"error_type": _ERROR_TYPE, "error_class": type(error).__name__, "message": message}


def _json_safe(value: Any) -> Any:
    """A tool's output in a form json can write, since an event whose
    content it cannot write is sent without any: a framework hands over what
    the tool returned, which can be any object."""
    if isinstance(value, str):
        return value
    from flightdeck_sensor.core.session import _json_default

    try:
        return json.loads(json.dumps(value, default=_json_default, allow_nan=False))
    except Exception:
        return str(value)
