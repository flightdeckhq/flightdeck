"""A fault of the sensor's own before a request costs a part of the report,
never the call: the provider gets the call as the caller made it, one WARNING
says what is missing, and the tokens count against the budget all the same.
What the sensor decides before a request (a stop, a budget block, a degrade)
acts whatever else failed (ARCHITECTURE.md, the sensor's design principles).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from flightdeck_sensor.core import faults
from flightdeck_sensor.core.exceptions import BudgetExceededError, DirectiveError
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.providers.anthropic import AnthropicProvider
from flightdeck_sensor.providers.litellm import LitellmProvider
from flightdeck_sensor.providers.openai import OpenAIProvider
from tests.unit.test_fault_log_lines import ADAPTERS, without_place
from tests.unit.test_one_shot_iterables import (
    CASES,
    OPENAI_MODEL,
    PROMPT,
    RAISING_ENTRIES,
    ROUTE,
    TOOL_OPENAI,
    _client,
    _events,
    _finish,
    _generator,
    _llm_events,
    _Midway,
    _moment,
    _outcome,
    _raising,
    _sdks_unpatched,  # noqa: F401  (unpatches the SDKs after each test, autouse)
    _sensored,
    _session,
    provider,  # noqa: F401  (the mocked provider)
)
from tests.unit.test_report_faults import _answer, _drive

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import respx

both_ways = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
both_captures = pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])

# The text of a fault, which can quote the caller's content.
SECRET = "SECRET-CONTENT-77b0"


class _Fault(Exception):
    """A fault inside the sensor."""


def _failing(*_args: Any, **_kwargs: Any) -> Any:
    raise _Fault(SECRET)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What was logged as a warning since the last look, without the
    places. The next look starts afresh: a line said before it is a WARNING
    again."""
    assert SECRET not in caplog.text
    assert PROMPT not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    said = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    faults.forget_lines()
    return [without_place(line) for line in said]


READ = (
    "Failed to read a call's arguments; they are passed on as they are, and the call is "
    "reported without its estimate and content (_Fault)"
)
COPY = "Failed to copy a call's arguments; it is reported without its content (_Fault)"
ESTIMATE = "Failed to estimate a call's tokens (_Fault)"
PRE_CALL = "Failed to report pre_call (_Fault)"
MODEL = "Failed to note the model a call asks for (_Fault)"
HAND_OVER = "Failed to hand over a call's arguments; they are passed on as they were (_Fault)"

# What of the sensor's work before a request fails -> (where, its line, whether
# the call's content is stored all the same).
FAULTS: dict[str, tuple[list[tuple[Any, str]], str, bool]] = {
    "looking for iterators": ([(base, "_to_read")], READ, False),
    "the estimate": (
        [(OpenAIProvider, "estimate_tokens"), (AnthropicProvider, "estimate_tokens")],
        ESTIMATE,
        True,
    ),
    "the copy for content": ([(base, "_snapshot")], COPY, False),
    "building the pre_call": ([(base, "_pre_call_event")], PRE_CALL, True),
    "noting the model": ([(Session, "record_requested_model")], MODEL, True),
}


def _reported(session: Session) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for event in _llm_events(session):
        out.setdefault(event["event_type"], []).append(event)
    return out


# ----- the call, on every path of the SDKs ------------------------------------------


@both_ways
@pytest.mark.parametrize("name", sorted(CASES))
def test_the_call_goes_out_as_the_caller_made_it_and_its_tokens_count(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    is_async: bool,
) -> None:
    """Every entry point, with an iterator among the arguments, which the
    sensor must not have used up."""
    sdk, route, build, call = CASES[name]
    routed = provider.routes[ROUTE[route]]
    unsensored = _outcome(
        lambda: call(_client(sdk, is_async), build(_generator)), is_async, routed, route
    )
    if unsensored[0] == "raised":
        pytest.skip("the SDK takes no iterator here")
    whole, client = _sensored("patched", sdk, is_async, monkeypatch, capture=True)
    _outcome(lambda: call(client, build(_generator)), is_async, routed, route)
    caplog.clear()
    for fault, (places, line, content_kept) in FAULTS.items():
        with monkeypatch.context() as broken:
            session, client = _sensored("patched", sdk, is_async, monkeypatch, capture=True)
            for owner, attr in places:
                broken.setattr(owner, attr, _failing)
            outcome = _outcome(
                lambda client=client: call(client, build(_generator)),  # type: ignore[misc]
                is_async,
                routed,
                route,
            )
        assert outcome == unsensored, fault
        assert _warnings(caplog) == [line], fault
        assert session.tokens_used == whole.tokens_used > 0, fault
        reported = _reported(session)
        ((kind, (event,)),) = [(k, v) for k, v in reported.items() if k != "pre_call"]
        assert kind == ("embeddings" if route == "embeddings" else "post_call")
        assert event["tokens_total"] == whole.tokens_used
        assert event["has_content"] is content_kept, fault
        assert (event["content"] is not None) is content_kept, fault
        assert ("pre_call" in reported) is (line != PRE_CALL)
        if line in (READ, ESTIMATE):
            (pre_call,) = reported["pre_call"]
            assert (pre_call["tokens_input"], pre_call["estimated_via"]) == (0, "none")


class _FailsAt:
    """``base._materialised`` that fails at its ``turn``-th call, wherever
    in the arguments that is; ``fired`` says that it did."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, turn: int) -> None:
        self._real, self._left, self.fired = base._materialised, turn, False
        monkeypatch.setattr(base, "_materialised", self)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self._left -= 1
        if self._left == 0:
            self.fired = True
            _failing()
        return self._real(*args, **kwargs)


# More calls than reading any case below takes.
MANY = 60


@both_ways
@pytest.mark.parametrize("name", sorted(CASES))
def test_an_iterator_the_sensor_had_begun_to_read_reaches_the_provider_whole(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    is_async: bool,
) -> None:
    sdk, route, build, call = CASES[name]
    routed = provider.routes[ROUTE[route]]
    unsensored = _outcome(
        lambda: call(_client(sdk, is_async), build(_generator)), is_async, routed, route
    )
    _session_, client = _sensored("patched", sdk, is_async, monkeypatch, capture=True)
    for turn in range(1, MANY):
        with monkeypatch.context() as broken:
            reader = _FailsAt(broken, turn)
            outcome = _outcome(lambda: call(client, build(_generator)), is_async, routed, route)
        assert outcome == unsensored, turn
        assert _warnings(caplog) == ([READ] if reader.fired else [])
        if not reader.fired:
            if turn == 1:
                pytest.skip("the SDK reads the iterator before the sensor is asked")
            return
    raise AssertionError("the walk never came to its end")


def _conversation(kind: Callable[[list[Any]], Any]) -> dict[str, Any]:
    """Iterators inside iterators, and one after them."""
    return {
        "model": OPENAI_MODEL,
        "messages": kind(
            [
                {"role": "system", "content": "s"},
                {"role": "user", "content": kind([{"type": "text", "text": "a"}, {"text": "b"}])},
                {"role": "user", "content": [kind([{"text": "c"}]), {"text": "d"}]},
            ]
        ),
        "tools": kind([TOOL_OPENAI, TOOL_OPENAI]),
        "stop": ["x"],
    }


def _listed(value: Any) -> Any:
    """``value`` with every iterator in it read."""
    if isinstance(value, dict):
        return {k: _listed(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)) or hasattr(value, "__next__"):
        return [_listed(v) for v in value]
    return value


def test_iterators_inside_iterators_are_handed_over_whole_wherever_the_read_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for turn in range(1, MANY):
        with monkeypatch.context() as broken:
            reader = _FailsAt(broken, turn)
            arguments = base.materialise_iterators(
                _conversation(_generator), lambda **sent: _listed(sent)
            )
        assert arguments.send(**arguments.kwargs) == _conversation(list), turn
        if not reader.fired:
            return
    raise AssertionError("the walk never came to its end")


def _assert_whole_or_says_so(kept: Any, given: Any) -> None:
    """What is kept of an iterator holds all the items ``given``, or can be
    told from a list that does: it is still an iterator, or a list with the
    ``error`` that cut it short. Whoever looks for something in a call's
    arguments later (the credentials an error can quote) must not take a part
    for the whole."""
    if hasattr(kept, "__next__") or getattr(kept, "error", None) is not None:
        return
    if isinstance(given, dict):
        assert kept.keys() == given.keys()
        for name, value in given.items():
            _assert_whole_or_says_so(kept[name], value)
    elif isinstance(given, list):
        assert len(kept) == len(given)
        for one, other in zip(kept, given, strict=True):
            _assert_whole_or_says_so(one, other)
    else:
        assert kept == given


@pytest.mark.parametrize("whose", ["the sensor's fault", "the caller's iterator"])
def test_an_iterator_read_in_part_is_never_kept_as_if_it_were_whole(
    monkeypatch: pytest.MonkeyPatch, whose: str
) -> None:
    """Wherever the reading stops: in an iterator, or in one inside it."""
    for turn in range(1, MANY):
        left = [turn]

        def failing(items: list[Any], left: list[int] = left) -> Iterator[Any]:
            for item in items:
                left[0] -= 1
                if left[0] == 0:
                    raise _Midway("the iterator failed")
                yield item

        with monkeypatch.context() as broken:
            if whose == "the sensor's fault":
                reader = _FailsAt(broken, turn)
                given = _conversation(_generator)
            else:
                given = _conversation(failing)
            kept = base.materialise_iterators(given, lambda **sent: sent).kwargs
        fired = reader.fired if whose == "the sensor's fault" else left[0] <= 0
        _assert_whole_or_says_so(kept, _conversation(list))
        if not fired:
            assert _listed(kept) == _conversation(list)
            return
    raise AssertionError("the walk never came to its end")


def test_arguments_the_sensor_could_not_read_are_not_read_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy of a stream is a call of its own from the same arguments, whose
    iterators the SDK has read by then: read again, they would look empty."""
    with monkeypatch.context() as broken:
        broken.setattr(base, "_to_read", _failing)
        first = base.materialise_iterators(_conversation(_generator), lambda **sent: _listed(sent))
    assert first.send(**first.kwargs) == _conversation(list)
    later = base.materialise_iterators(first.kwargs, lambda **sent: sent)
    assert later.kwargs is first.kwargs
    assert later.kwargs.without_content  # type: ignore[attr-defined]


def test_one_iterator_given_in_two_places_reaches_the_sdk_as_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whichever place is read first gets its items, wherever the sensor
    failed: after it had read one place, or both."""

    def given() -> dict[str, Any]:
        shared = _generator([{"role": "user", "content": "a"}, {"role": "user", "content": "b"}])
        return {"model": OPENAI_MODEL, "messages": shared, "tools": [shared]}

    unsensored = _listed(given())
    assert unsensored["messages"]
    assert unsensored["tools"] == [[]]
    for turn in range(1, MANY):
        with monkeypatch.context() as broken:
            reader = _FailsAt(broken, turn)
            arguments = base.materialise_iterators(given(), lambda **sent: _listed(sent))
        assert arguments.send(**arguments.kwargs) == unsensored, turn
        if not reader.fired:
            break
    # Failing once both were read, as they are handed over.
    arguments = base.materialise_iterators(given(), lambda **sent: _listed(sent))
    monkeypatch.setattr(base, "_as_sent", _failing)
    assert arguments.send(**arguments.kwargs) == unsensored


def test_arguments_without_an_iterator_are_the_callers_own_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An object that cannot even be asked for its class, as a proxy to
    nothing (a web framework's request outside a request) cannot."""

    class Unbound:
        @property
        def __class__(self) -> Any:
            raise _Fault(SECRET)

    kwargs = {"model": "m", "messages": [{"role": "user", "content": PROMPT}, Unbound()]}
    arguments = base.materialise_iterators(kwargs, lambda **sent: sent)
    sent = arguments.send(**arguments.kwargs)
    assert sent["messages"] is kwargs["messages"]


@both_ways
@pytest.mark.parametrize("name", sorted(RAISING_ENTRIES))
def test_the_callers_iterator_that_fails_raises_as_without_the_sensor(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    is_async: bool,
) -> None:
    """The caller's error stays the caller's: raised by the SDK, at the same
    step, and reported as the call failing."""
    sdk, call = RAISING_ENTRIES[name]
    unsensored = _moment(lambda: call(_client(sdk, is_async), {"messages": _raising()}), is_async)
    for turn in (1, 2):
        session, client = _sensored("patched", sdk, is_async, monkeypatch, capture=True)
        with monkeypatch.context() as broken:
            assert _FailsAt(broken, turn)
            sensored = _moment(lambda c=client: call(c, {"messages": _raising()}), is_async)  # type: ignore[misc]
        assert sensored == unsensored
        assert [e["event_type"] for e in _events(session)][-1] == "llm_error"


def test_a_failing_iterator_is_told_from_a_fault_in_reading_what_it_gave(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The iterator's own exception is handed to the SDK; the sensor's is
    not, and what the iterator had left is."""
    left = _raising()
    with monkeypatch.context() as broken:
        _FailsAt(broken, 2)
        arguments = base.materialise_iterators({"messages": left}, lambda **sent: sent["messages"])
    handed = arguments.send(**arguments.kwargs)
    assert next(handed) == {"role": "user", "content": PROMPT}
    with pytest.raises(_Midway):
        next(handed)
    assert _warnings(caplog) == [READ]


@both_ways
def test_a_fault_as_the_arguments_are_handed_over_leaves_the_sdk_the_callers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, is_async: bool
) -> None:
    session = _session(capture=True)
    # A degrade swapped the model meanwhile: that stays.
    session.policy.set_degrade_model("small")
    monkeypatch.setattr(base, "_as_sent", _failing)
    received: dict[str, Any] = {}

    def real_fn(**sent: Any) -> Any:
        received.update(_listed(sent))
        return _answer()

    _call(real_fn, session, is_async, _conversation(_generator))
    assert received == {**_conversation(list), "model": "small"}
    assert _warnings(caplog) == [HAND_OVER]
    (post_call,) = _reported(session)["post_call"]
    assert post_call["content"]["messages"] == _conversation(list)["messages"]


# ----- an estimate that is no number of tokens -------------------------------------------

# What a gateway, or a library, can give in place of a count.
NO_COUNTS: dict[str, Any] = {
    "null": None,
    "text": "12",
    "below zero": -1,
    "a fraction": 1.5,
    "a boolean": True,
}


@both_ways
@pytest.mark.parametrize("answer", ["{}", "null", "text"])
@pytest.mark.parametrize("policy", [False, True], ids=["no policy", "a policy"])
def test_an_anthropic_count_that_is_no_number_is_estimated_from_the_characters(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    policy: bool,
    is_async: bool,
) -> None:
    """The SDK hands on a 200 answer of ``count_tokens`` as it came. The
    budget still sees the call."""
    body = {} if answer == "{}" else {"input_tokens": NO_COUNTS[answer]}
    provider.routes["count"].side_effect = None
    provider.routes["count"].return_value = httpx.Response(200, json=body)
    session, client = _sensored("patched", "anthropic", is_async, monkeypatch, capture=False)
    if policy:
        session.policy = PolicyCache(token_limit=1_000_000)
    make = CASES["anthropic create messages"][3]
    messages = {"messages": [{"role": "user", "content": PROMPT}]}
    sent = _outcome(lambda: make(client, messages), is_async, provider.routes["anthropic"], "a")
    assert sent[0] == "sent"
    assert provider.routes["count"].called
    (pre_call,) = _reported(session)["pre_call"]
    assert pre_call["estimated_via"] == "heuristic"
    assert pre_call["tokens_input"] > 0
    session.policy = PolicyCache(token_limit=1, block_at_pct=100)
    session._tokens_used = 0
    with pytest.raises(BudgetExceededError):
        _finish(make(client, messages), is_async)


@pytest.mark.parametrize("count", NO_COUNTS.values(), ids=NO_COUNTS)
def test_a_litellm_count_that_is_no_number_is_estimated_from_the_characters(
    monkeypatch: pytest.MonkeyPatch, count: Any
) -> None:
    litellm = pytest.importorskip("litellm")
    monkeypatch.setattr(litellm, "token_counter", lambda **_kwargs: count)
    kwargs = {"model": "m", "messages": [{"role": "user", "content": PROMPT}]}
    estimated, via = LitellmProvider().estimate_tokens(kwargs)
    assert type(estimated) is int
    assert (estimated > 0, via) == (True, "heuristic")


@pytest.mark.parametrize("name", ADAPTERS)
def test_every_adapters_own_estimate_is_a_number_of_tokens(name: str) -> None:
    kwargs = {
        "model": "m",
        "messages": [{"role": "user", "content": PROMPT}],
        "input": PROMPT,
        "contents": PROMPT,
        "prompt": PROMPT,
    }
    estimated, via = ADAPTERS[name](False).estimate_tokens(kwargs)
    assert type(estimated) is int
    assert estimated > 0
    assert via in ("tiktoken", "heuristic")


@both_ways
@pytest.mark.parametrize(
    "estimate", [*((n, "tiktoken") for n in NO_COUNTS.values()), None], ids=repr
)
def test_an_adapters_estimate_that_is_no_number_costs_the_estimate_alone(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    estimate: Any,
    is_async: bool,
) -> None:
    monkeypatch.setattr(OpenAIProvider, "estimate_tokens", lambda *_args: estimate)
    session = _session(capture=False)
    session.policy = PolicyCache(token_limit=1_000_000)
    answer = _answer()
    assert _call(lambda **_kwargs: answer, session, is_async) is answer
    assert _warnings(caplog) == ["Failed to estimate a call's tokens (TypeError)"]
    (pre_call,) = _reported(session)["pre_call"]
    assert (pre_call["tokens_input"], pre_call["estimated_via"]) == (0, "none")
    assert session.tokens_used == 5


# ----- what the sensor decides ---------------------------------------------------------


def _call(
    real_fn: Callable[..., Any],
    session: Session,
    is_async: bool,
    kwargs: dict[str, Any] | None = None,
    stream: bool = False,
) -> Any:
    if kwargs is None:
        kwargs = {"model": OPENAI_MODEL, "messages": [{"role": "user", "content": PROMPT}]}
    adapter = OpenAIProvider(capture_prompts=session.config.capture_prompts)
    if not is_async:
        if stream:
            return base.call_stream(real_fn, kwargs, session, adapter).open()
        return base.call(real_fn, kwargs, session, adapter)

    async def async_real_fn(**sent: Any) -> Any:
        return real_fn(**sent)

    if stream:
        return _drive(base.call_stream_async(async_real_fn, kwargs, session, adapter).open())
    return _drive(base.call_async(async_real_fn, kwargs, session, adapter))


# Everything before a request that is not a decision.
BOOKKEEPING: list[tuple[Any, str]] = [
    (base, "_to_read"),
    (base, "_snapshot"),
    (base, "drain_deferred_settles"),
    (base, "_pre_call_event"),
    (base, "_pre_call_decision"),
    (base, "_report_block"),
    (base, "_report_warn"),
    (OpenAIProvider, "estimate_tokens"),
    (OpenAIProvider, "get_model"),
    (Session, "record_requested_model"),
    (Session, "_build_payload"),
    (Session, "send"),
]


@pytest.fixture()
def _bookkeeping_fails(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for owner, attr in BOOKKEEPING:
        monkeypatch.setattr(owner, attr, _failing)
    yield


@both_ways
@both_captures
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
@pytest.mark.usefixtures("_bookkeeping_fails")
def test_a_block_and_a_stop_refuse_the_call_whatever_else_fails(
    caplog: pytest.LogCaptureFixture, capture: bool, stream: bool, is_async: bool
) -> None:
    sent: list[Any] = []
    blocked = _session(capture=capture)
    blocked.policy = PolicyCache(token_limit=100, block_at_pct=100)
    blocked._tokens_used = 100
    with pytest.raises(BudgetExceededError):
        _call(lambda **kw: sent.append(kw), blocked, is_async, stream=stream)
    assert "Failed to report policy_block; the call is refused (_Fault)" in _warnings(caplog)
    stopped = _session(capture=capture)
    stopped._shutdown_requested, stopped._shutdown_reason = True, "stopped"
    with pytest.raises(DirectiveError):
        _call(lambda **kw: sent.append(kw), stopped, is_async, stream=stream)
    assert sent == []
    _warnings(caplog)


@both_ways
@both_captures
@pytest.mark.usefixtures("_bookkeeping_fails")
def test_a_degrade_swaps_the_model_and_a_warned_call_goes_out_whatever_else_fails(
    caplog: pytest.LogCaptureFixture, capture: bool, is_async: bool
) -> None:
    sent: list[Any] = []

    def real_fn(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return answer

    answer = _answer()
    degraded = _session(capture=capture)
    degraded.policy.set_degrade_model("small")
    assert _call(real_fn, degraded, is_async) is answer
    warned = _session(capture=capture)
    warned.policy = PolicyCache(token_limit=100, warn_at_pct=0, block_at_pct=100)
    assert _call(real_fn, warned, is_async) is answer
    assert [kwargs["model"] for kwargs in sent] == ["small", OPENAI_MODEL]
    assert "Failed to report policy_warn (_Fault)" in _warnings(caplog)


@both_ways
@pytest.mark.parametrize(
    "fault", ["looking for iterators", "the estimate", "the copy for content", "noting the model"]
)
def test_the_next_call_is_blocked_on_the_tokens_of_one_the_sensor_could_not_prepare(
    monkeypatch: pytest.MonkeyPatch, fault: str, is_async: bool
) -> None:
    """A fault before every call cannot turn the budget off."""
    session = _session(capture=True)
    session.policy = PolicyCache(token_limit=1_000, block_at_pct=100)
    for owner, attr in FAULTS[fault][0]:
        monkeypatch.setattr(owner, attr, _failing)
    _call(lambda **_kwargs: _answer(tokens=5_000), session, is_async)
    assert session.tokens_used == 5_000
    with pytest.raises(BudgetExceededError):
        _call(lambda **_kwargs: _answer(), session, is_async)


@both_ways
def test_a_fault_in_the_decision_itself_is_raised_and_nothing_is_sent(is_async: bool) -> None:
    sent: list[Any] = []
    for decision in ("check", "raise_if_shutdown"):
        session = _session(capture=True)
        setattr(session.policy if decision == "check" else session, decision, _failing)
        with pytest.raises(_Fault):
            _call(lambda **kw: sent.append(kw), session, is_async)
    assert sent == []


@both_ways
@pytest.mark.parametrize(
    ("owner", "attr"),
    [
        (base, "_to_read"),
        (base, "_snapshot"),
        (base, "_pre_call_event"),
        (OpenAIProvider, "estimate_tokens"),
    ],
    ids=["read", "copy", "pre_call", "estimate"],
)
def test_what_is_not_an_exception_passes(
    monkeypatch: pytest.MonkeyPatch, owner: Any, attr: str, is_async: bool
) -> None:
    for stop in (KeyboardInterrupt(), SystemExit(3)):

        def interrupted(*_args: Any, stop: BaseException = stop, **_kwargs: Any) -> Any:
            raise stop

        monkeypatch.setattr(owner, attr, interrupted)
        with pytest.raises(type(stop)) as raised:
            _call(lambda **_kwargs: _answer(), _session(capture=True), is_async)
        assert raised.value is stop


def test_a_call_the_sdk_refuses_raises_the_sdks_error_when_its_pre_call_cannot_be_built(
    provider: respx.MockRouter,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``messages.stream()``, whose SDK reads the arguments at the call or as
    the manager is entered."""
    session, client = _sensored("patched", "anthropic", False, monkeypatch, capture=True)
    monkeypatch.setattr(base, "_pre_call_event", _failing)
    with (
        pytest.raises(_Midway),
        client.messages.stream(model="claude-opus-4-7", max_tokens=10, messages=_raising()),
    ):
        pass
    assert _warnings(caplog) == [PRE_CALL]
    assert [e["event_type"] for e in _events(session)] == ["llm_error"]


def test_a_streams_held_events_that_cannot_be_sent_leave_the_stream_open(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stream that sends its request at its first read holds its events
    until then."""
    session = _session(capture=False)
    guard = base.call_stream(
        lambda **_kwargs: iter(["a", "b"]),
        {"model": "m", "messages": [], "stream": True},
        session,
        OpenAIProvider(),
        sent_on_first_read=lambda _stream: True,
    ).open()
    monkeypatch.setattr(session, "send", _failing)
    assert list(guard) == ["a", "b"]
    assert "Failed to send a pre_call event (_Fault)" in _warnings(caplog)
