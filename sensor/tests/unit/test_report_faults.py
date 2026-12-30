"""A fault of the sensor's own while it builds or sends a call's report
costs that report: the caller gets what the call returned or raised, and
one WARNING names the fault's class and its place in the sensor. What the
sensor raises on purpose to stop a call passes, and so does what is not an
``Exception`` (ARCHITECTURE.md, the sensor's design principles).
"""

from __future__ import annotations

import asyncio
import logging
import traceback
import types
from typing import TYPE_CHECKING, Any

import pytest

from flightdeck_sensor.core.exceptions import (
    BudgetExceededError,
    DirectiveError,
    MCPPolicyBlocked,
)
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.providers.openai import OpenAIProvider
from tests.unit.test_fault_log_lines import without_place
from tests.unit.test_one_shot_iterables import (
    OPENAI_MODEL,
    PROMPT,
    _blocking,
    _call_events,
    _sdks_unpatched,  # noqa: F401  (unpatches the SDKs after each test, autouse)
    _sensored,
    _session,
    provider,  # noqa: F401  (the mocked provider)
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    import respx

    from flightdeck_sensor.core.session import Session

both_ways = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])

# The text of a fault, which can quote the caller's content.
SECRET = "SECRET-CONTENT-3f1c"


class _Fault(Exception):
    """A fault inside the sensor."""


def _drive(coroutine: Coroutine[Any, Any, Any]) -> Any:
    """Run a coroutine that waits for nothing, with no event loop of its own
    between what it raises and the test."""
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("the coroutine waited")


def _plain_call(real_fn: Callable[..., Any], session: Session, is_async: bool) -> Any:
    """A plain call through the sensor, over ``real_fn``."""
    kwargs = {"model": OPENAI_MODEL, "messages": [{"role": "user", "content": PROMPT}]}
    adapter = OpenAIProvider(capture_prompts=True)
    if not is_async:
        return base.call(real_fn, kwargs, session, adapter)

    async def async_real_fn(**call_kwargs: Any) -> Any:
        return real_fn(**call_kwargs)

    return _drive(base.call_async(async_real_fn, kwargs, session, adapter))


def _answer(tokens: int = 5) -> Any:
    usage = types.SimpleNamespace(
        prompt_tokens=tokens - 2, completion_tokens=2, total_tokens=tokens
    )
    return types.SimpleNamespace(model=OPENAI_MODEL, usage=usage)


def _raising(exc: BaseException) -> Callable[..., Any]:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return boom


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    assert SECRET not in caplog.text
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    return [without_place(line) for line in lines]


# ----- the caller's result -----------------------------------------------------

# Where a report can fail: what of the sensor's own is made to raise.
FAULTS: dict[str, tuple[Any, str]] = {
    "resolving the arguments": (base, "_captured"),
    "reading the content": (OpenAIProvider, "extract_content"),
    "the token fields": (base, "_add_token_cost_fields"),
    "a stop reason's error": (base, "_emit_stop_reason_error"),
}


@both_ways
@pytest.mark.parametrize("fault", FAULTS)
def test_a_fault_in_a_plain_calls_report_leaves_the_caller_its_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fault: str, is_async: bool
) -> None:
    monkeypatch.setattr(*FAULTS[fault], _raising(_Fault(SECRET)))
    answer = _answer()
    assert _plain_call(lambda **_kwargs: answer, _session(capture=True), is_async) is answer
    assert _warnings(caplog) == ["Failed to post post_call (_Fault)"]


@both_ways
def test_a_fault_in_sending_a_plain_calls_report_leaves_the_caller_its_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, is_async: bool
) -> None:
    session = _session(capture=False)
    answer = _answer()

    def real_fn(**_kwargs: Any) -> Any:
        # Broken once the provider has the request, so only the report's
        # send is.
        monkeypatch.setattr(session, "send", _raising(_Fault(SECRET)))
        return answer

    assert _plain_call(real_fn, session, is_async) is answer
    assert _warnings(caplog) == ["Failed to post post_call (_Fault)"]


def _through(open_view: Callable[[Any, dict[str, Any]], Any], *, stream: bool) -> Any:
    """An SDK call whose result is read to its end, as text."""

    def run(client: Any, is_async: bool) -> str:
        kwargs = {
            "model": OPENAI_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            **({"stream": True} if stream else {}),
        }
        if not is_async:
            result = open_view(client.chat.completions, kwargs)
            if hasattr(result, "parse"):
                result = result.parse()
            if stream:
                return "".join(c.choices[0].delta.content or "" for c in result)
            return str(result.choices[0].message.content)

        async def read() -> str:
            result = await open_view(client.chat.completions, kwargs)
            if hasattr(result, "parse"):
                result = result.parse()
            if stream:
                return "".join([c.choices[0].delta.content or "" async for c in result])
            return str(result.choices[0].message.content)

        return asyncio.run(read())

    return run


# The ways a call can be made, each through the SDK.
PATHS: dict[str, Any] = {
    "plain": _through(lambda chat, kwargs: chat.create(**kwargs), stream=False),
    "streamed": _through(lambda chat, kwargs: chat.create(**kwargs), stream=True),
    "raw view": _through(
        lambda chat, kwargs: chat.with_raw_response.create(**kwargs), stream=False
    ),
    "raw view, streamed": _through(
        lambda chat, kwargs: chat.with_raw_response.create(**kwargs), stream=True
    ),
}


@both_ways
@pytest.mark.parametrize("path", PATHS)
def test_a_fault_in_a_calls_report_leaves_the_caller_its_answer_on_every_path(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
    is_async: bool,
) -> None:
    session, client = _sensored("patched", "openai", is_async, monkeypatch, capture=True)
    monkeypatch.setattr(base, "_post_call", _raising(_Fault(SECRET)))
    assert PATHS[path](client, is_async) == "Hello"
    assert _call_events(session) == ["pre_call"]
    (warning,) = _warnings(caplog)
    assert warning.startswith("Failed to post ")
    assert warning.endswith("(_Fault)")


def test_a_fault_in_a_streaming_views_report_leaves_the_caller_its_answer(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, client = _sensored("patched", "openai", False, monkeypatch, capture=True)
    monkeypatch.setattr(base, "_post_call", _raising(_Fault(SECRET)))
    with client.chat.completions.with_streaming_response.create(
        model=OPENAI_MODEL, messages=[{"role": "user", "content": "hi"}]
    ) as response:
        assert response.parse().choices[0].message.content == "Hello"
    assert _call_events(session) == ["pre_call"]
    assert _warnings(caplog) == ["Failed to post deferred post_call (_Fault)"]


@both_ways
def test_a_fault_in_the_report_of_a_stream_answered_whole_leaves_the_caller_its_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, is_async: bool
) -> None:
    """A call that asked to stream and got a whole response back (litellm's
    ``mock_response``) is reported as the plain call it was."""
    monkeypatch.setattr(base, "_captured", _raising(_Fault(SECRET)))
    answer = _answer()
    kwargs = {"model": OPENAI_MODEL, "messages": [], "stream": True}
    session, adapter = _session(capture=True), OpenAIProvider(capture_prompts=True)
    if is_async:

        async def real_fn(**_kwargs: Any) -> Any:
            return answer

        guard: Any = base.call_stream_async(real_fn, kwargs, session, adapter)
        _drive(guard.open())
    else:
        guard = base.call_stream(lambda **_kwargs: answer, kwargs, session, adapter).open()
    assert guard.whole_response() is answer
    assert _warnings(caplog) == ["Failed to post post_call (_Fault)"]


@both_ways
def test_a_fault_in_a_failed_calls_report_leaves_the_caller_its_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, is_async: bool
) -> None:
    monkeypatch.setattr(base, "_enqueue_error_event", _raising(_Fault(SECRET)))
    error = ValueError("the provider's")
    with pytest.raises(ValueError) as raised:  # noqa: PT011  (the identity is asserted)
        _plain_call(_raising(error), _session(capture=True), is_async)
    assert raised.value is error
    assert _warnings(caplog) == ["Failed to emit llm_error event (_Fault)"]


# ----- what still passes -------------------------------------------------------


def _stops() -> list[Exception]:
    """The exceptions the sensor raises to stop a call."""
    return [
        BudgetExceededError("s", 2, 1),
        DirectiveError("shutdown", "stopped"),
        MCPPolicyBlocked(
            server_url="https://mcp.example.com",
            server_name="m",
            fingerprint="f",
            policy_id="p",
            decision_path="mode_default",
        ),
    ]


def _not_exceptions(is_async: bool) -> list[BaseException]:
    cancelled = [asyncio.CancelledError()] if is_async else []
    return [KeyboardInterrupt(), SystemExit(3), *cancelled]


@both_ways
def test_the_exception_of_the_provider_call_reaches_the_caller_unchanged(is_async: bool) -> None:
    """The same object, whose traceback ends where it was raised, with
    nothing of the sensor's chained to it."""
    raised: list[BaseException] = [ValueError("the provider's"), RuntimeError("the caller's")]
    for exc in [*raised, *_stops(), *_not_exceptions(is_async)]:
        with pytest.raises(type(exc)) as caught:
            _plain_call(_raising(exc), _session(capture=True), is_async)
        assert caught.value is exc
        assert exc.__cause__ is None
        assert exc.__context__ is None
        frames = traceback.extract_tb(exc.__traceback__)
        assert frames[-1].name == "boom"
        assert frames[-1].filename == __file__


@both_ways
def test_what_is_raised_to_stop_a_call_passes_through_its_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, is_async: bool
) -> None:
    for exc in [*_stops(), *_not_exceptions(is_async)]:
        monkeypatch.setattr(base, "_post_call", _raising(exc))
        with pytest.raises(type(exc)) as caught:
            _plain_call(lambda **_kwargs: _answer(), _session(capture=True), is_async)
        assert caught.value is exc
    assert _warnings(caplog) == []


@both_ways
def test_a_policy_block_and_a_shutdown_refuse_the_call_before_it_is_sent(is_async: bool) -> None:
    sent: list[Any] = []

    def real_fn(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return _answer()

    with pytest.raises(BudgetExceededError):
        _plain_call(real_fn, _blocking(_session(capture=True)), is_async)
    stopped = _session(capture=True)
    stopped._shutdown_requested, stopped._shutdown_reason = True, "stopped"
    with pytest.raises(DirectiveError):
        _plain_call(real_fn, stopped, is_async)
    assert sent == []


# ----- enforcement ---------------------------------------------------------------


@both_ways
@pytest.mark.parametrize("fault", FAULTS)
def test_a_call_whose_report_failed_counts_against_the_budget(
    monkeypatch: pytest.MonkeyPatch, fault: str, is_async: bool
) -> None:
    """The next call's policy check sees the tokens of a call whose report
    was lost: a fault on every call cannot turn the budget off."""
    session = _session(capture=True)
    session.policy = PolicyCache(token_limit=1_000, block_at_pct=100)
    monkeypatch.setattr(*FAULTS[fault], _raising(_Fault(SECRET)))
    _plain_call(lambda **_kwargs: _answer(tokens=5_000), session, is_async)
    assert session.tokens_used == 5_000
    with pytest.raises(BudgetExceededError):
        _plain_call(lambda **_kwargs: _answer(), session, is_async)
    assert session.tokens_used == 5_000


def test_a_stream_whose_report_failed_counts_against_the_budget(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, client = _sensored("patched", "openai", False, monkeypatch, capture=True)
    monkeypatch.setattr(base, "_captured", _raising(_Fault(SECRET)))
    assert PATHS["streamed"](client, False) == "Hello"
    assert _call_events(session) == ["pre_call"]
    assert session.tokens_used == 5
