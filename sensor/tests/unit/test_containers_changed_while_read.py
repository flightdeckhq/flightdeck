"""A dict, set or list the sensor does not own can change while the sensor
reads it: the caller's other threads write into the arguments of a call,
litellm's logging thread into its ``metadata``. The sensor reads such a
container in one step and works on what it read, so no walk of it fails
and none mixes two states of it.

Each test puts the change where it hurts: at a chosen point of the walk,
run by an item of the container as the sensor reads that item
(:class:`_OtherCode`), or by a second thread released at that point.
"""

from __future__ import annotations

import collections
import collections.abc
import sys
import threading
import types
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import openai
import pytest
import respx

import flightdeck_sensor
from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.interceptor import base, raw_views
from flightdeck_sensor.providers import google, google_interactions
from flightdeck_sensor.providers import litellm as litellm_provider
from flightdeck_sensor.providers import openai as openai_provider
from flightdeck_sensor.providers.openai import OpenAIProvider
from flightdeck_sensor.transport import body_limit
from tests.unit.test_fault_log_lines import without_place
from tests.unit.test_one_shot_iterables import COMPLETION, OPENAI_MODEL, _events, _session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# A bound for a wait on another thread; no test waits for it to pass.
_WAIT_SECS = 20


class _OtherCode:
    """An item whose reading gives other code a turn, as the interpreter
    does when it switches threads there: asking for its class (which
    ``isinstance`` does), its hash or its text runs ``turn``. Nothing runs
    before ``turn`` is set, so a container can be filled with it."""

    turn: Callable[[], None] | None = None
    turns = 0

    def _run(self) -> None:
        if self.turn is not None:
            self.turns += 1
            self.turn()

    @property
    def __class__(self) -> type:
        self._run()
        return _OtherCode

    def __hash__(self) -> int:
        self._run()
        return id(self)

    def __eq__(self, other: object) -> bool:
        return self is other

    def __str__(self) -> str:
        self._run()
        return "other"


def _adds_an_entry_to(holder: dict[Any, Any]) -> Callable[[], None]:
    def turn() -> None:
        holder[f"added {len(holder)}"] = None

    return turn


def _dumped(value: Any) -> Any:
    raise AssertionError(f"no model to dump: {value!r}")


# Every walk over the entries of a dict the caller or the provider's SDK
# holds, given that dict.
WALKS_OVER_VALUES: dict[str, Callable[[dict[Any, Any]], Any]] = {
    "the look for iterators": base._to_read,
    "the read of iterators": lambda held: base._materialised(held, []),
    "the look for read iterators": base._holds_read_iterator,
    "the copy kept for content": lambda held: base._snapshot(held, 0, _dumped),
    "the content's arguments": base.as_received,
    "the OpenAI estimate": openai_provider._without_binary_payloads,
    "the Gemini estimate": google._without_inline_data,
    "a Gemini request's JSON": google._as_json,
    "the Gemini interaction estimate": google_interactions._measure,
    "a Gemini interaction's delta": lambda held: google_interactions._merge(
        dict.fromkeys(held, []), held
    ),
    "a litellm price entry": lambda held: litellm_provider._says_free(held),
    "the cut of a large event": lambda held: body_limit._cap_strings(held, 8),
    "the measure of a large event": body_limit._longest_string_bytes,
}
WALKS_OVER_KEYS: dict[str, Callable[[dict[Any, Any]], Any]] = {
    "a view's request headers": lambda held: raw_views.raw_response_mode({"extra_headers": held}),
    "a helper's request headers": lambda held: openai_provider._is_helper_request(
        {"extra_headers": held}
    ),
    "a hosted tool's action": lambda held: openai_provider._hosted_tool_input(
        {"action": held}, "web_search_call"
    ),
    "Gemini's response headers": lambda held: google._header(held, "x-gemini-service-tier"),
}


@pytest.mark.parametrize("name", WALKS_OVER_VALUES)
def test_a_dict_that_changes_as_its_values_are_read_is_read_as_it_was(name: str) -> None:
    other = _OtherCode()
    held: dict[Any, Any] = {"cost a": 0, "cost b": other, "cost c": "text"}
    other.turn = _adds_an_entry_to(held)
    WALKS_OVER_VALUES[name](held)
    assert other.turns, "the walk never read the item"


@pytest.mark.parametrize("name", WALKS_OVER_KEYS)
def test_a_dict_that_changes_as_its_keys_are_read_is_read_as_it_was(name: str) -> None:
    # Gemini's header read hides its own failure; the header it looks for
    # is then missing, which is what this one shows.
    other = _OtherCode()
    held: dict[Any, Any] = {other: "1", "x-gemini-service-tier": "priority"}
    other.turn = _adds_an_entry_to(held)
    read = WALKS_OVER_KEYS[name](held)
    assert other.turns, "the walk never read the key"
    if name == "Gemini's response headers":
        assert read == "priority"


def test_the_agent_sdk_options_that_change_as_they_are_read_are_read_as_they_were(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sdk = pytest.importorskip("claude_agent_sdk")
    from flightdeck_sensor.interceptor import (
        claude_agent_sdk,
        claude_agent_sdk_turn,
        claude_agent_sdk_usage,
    )

    monkeypatch.setattr(claude_agent_sdk, "_sdk", sdk)

    def read(walk: Callable[[dict[Any, Any]], Any], *, as_key: bool) -> None:
        other = _OtherCode()
        held: dict[Any, Any] = {other: []} if as_key else {"first": other}
        held["last"] = []
        other.turn = _adds_an_entry_to(held)
        walk(held)
        assert other.turns, "the walk never read the item"

    options = types.SimpleNamespace
    read(lambda held: claude_agent_sdk.run_env(options(env=held)), as_key=False)
    read(lambda held: claude_agent_sdk._resumes(options(extra_args=held)), as_key=True)
    read(lambda held: claude_agent_sdk.SdkRun(MagicMock(), env={}, mcp_servers=held), as_key=True)
    run: Any = options(pre_tool_use=None, user_prompt_submit=None)
    read(
        lambda held: claude_agent_sdk._with_hooks(
            sdk.ClaudeAgentOptions(hooks=held), run, observe_results=False
        ),
        as_key=True,
    )
    read(lambda held: claude_agent_sdk_turn._cost_basis(options(model_usage=held)), as_key=False)
    read(
        lambda held: claude_agent_sdk_usage.UsageLedger()._stated(options(model_usage=held)),
        as_key=False,
    )


def test_a_set_that_changes_as_it_is_read_is_stored_as_it_was() -> None:
    other = _OtherCode()
    held = {other}
    other.turn = lambda: held.add(object())
    assert base.as_received(held) == [other]
    assert other.turns


def test_a_list_that_shrinks_as_an_item_of_it_is_read_is_stored_as_it_was() -> None:
    held: list[Any] = []

    class _Emptying(collections.abc.Mapping):  # type: ignore[type-arg]
        def __getitem__(self, key: str) -> int:
            return 1

        def __iter__(self) -> Iterator[str]:
            held.clear()
            return iter(["k"])

        def __len__(self) -> int:
            return 1

    held.extend([_Emptying(), "last"])
    assert base.as_received(held) == [{"k": 1}, "last"]


def test_what_was_read_is_the_same_object_unless_an_item_changed() -> None:
    """Nothing is copied into the result for arguments that need no other
    form; otherwise only the containers on the path to the change are new."""
    unchanged = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    kept = {"type": "text", "text": "hi"}
    changed = {"role": "user", "content": [kept, {"tags": {1}}]}
    messages = [unchanged, changed]
    assert base.as_received([unchanged]) is not None
    same = [unchanged]
    assert base.as_received(same) is same
    received = base.as_received(messages)
    assert received == [unchanged, {"role": "user", "content": [kept, {"tags": [1]}]}]
    assert received is not messages
    assert received[0] is unchanged
    assert received[1]["content"][0] is kept
    assert changed["content"][1] == {"tags": {1}}


def test_copying_a_dict_asks_no_key_for_its_hash() -> None:
    """A dict keeps its keys' hashes, so a copy runs no code of theirs for
    them, and with the GIL no other thread gets its turn there."""
    other = _OtherCode()
    held: dict[Any, Any] = {other: 1, "k": 2}
    other.turn = _adds_an_entry_to(held)
    copied = dict_copy(held)
    assert not other.turns
    assert len(copied) == 2
    other.turn = None
    assert copied == {other: 1, "k": 2}


def test_a_dict_subclass_is_copied_in_its_own_order() -> None:
    held = collections.OrderedDict(a=1, b=2)
    held.move_to_end("a")
    copied = dict_copy(held)
    assert type(copied) is dict
    assert list(copied) == ["b", "a"]


@pytest.mark.parametrize("by_thread", [False, True], ids=["by the item", "by a second thread"])
def test_a_message_that_changes_while_its_content_is_read_goes_out_metered(
    by_thread: bool,
) -> None:
    """The caller's message holds a generator, which the sensor reads before
    the request is built; an entry is added to that message meanwhile."""
    message: dict[str, Any] = {"role": "user"}
    reading, written = threading.Event(), threading.Event()

    def write() -> None:
        if by_thread:
            reading.wait(_WAIT_SECS)
        message["name"] = "added"
        written.set()

    def content() -> Iterator[dict[str, Any]]:
        yield {"type": "text", "text": "hi"}
        if by_thread:
            reading.set()
            assert written.wait(_WAIT_SECS)
        else:
            write()

    message["content"] = content()
    writer = threading.Thread(target=write)
    if by_thread:
        writer.start()
    session = _session(capture=True)
    response = types.SimpleNamespace(model=OPENAI_MODEL)
    sent: dict[str, Any] = {}

    def real_fn(**kwargs: Any) -> Any:
        sent.update(kwargs)
        return response

    result = base.call(
        real_fn,
        {"model": OPENAI_MODEL, "messages": [message]},
        session,
        OpenAIProvider(capture_prompts=True),
    )
    if by_thread:
        writer.join(_WAIT_SECS)
    assert result is response
    assert message["name"] == "added"
    assert sent["messages"][0]["role"] == "user"
    assert [e["event_type"] for e in _events(session)] == ["pre_call", "post_call"]


class _HeldUntilRead(_OtherCode):
    """An item of a litellm call's ``metadata`` that gives litellm's logging
    thread its turn when the sensor reads it, and only then: litellm reads
    its own metadata too."""

    def _run(self) -> None:
        reader = sys._getframe(2).f_globals.get("__name__", "")
        if reader.startswith(("flightdeck_sensor", __name__)):
            super()._run()


def _read_live(call_kwargs: dict[str, Any]) -> dict[str, Any]:
    """The arguments for content capture, with the caller's ``metadata``
    walked as it stands: the read that fails when litellm writes into it."""
    for item in call_kwargs["metadata"].values():
        isinstance(item, dict)
    return dict(call_kwargs)


@pytest.mark.parametrize("read_live", [False, True], ids=["as read", "read live"])
def test_litellms_logging_thread_writes_into_the_metadata_while_the_call_is_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, read_live: bool
) -> None:
    """litellm's logging thread adds ``hidden_params`` to the caller's own
    ``metadata`` once ``completion`` has returned to the sensor. That thread
    is held here until the sensor reads the metadata, if it ever does, and
    has written before the sensor goes on. The sensor does not read it; put
    back a read that fails there, and the caller still gets its answer."""
    litellm = pytest.importorskip("litellm")
    from litellm.litellm_core_utils.litellm_logging import Logging

    from flightdeck_sensor.interceptor.litellm import (
        patch_litellm_functions,
        unpatch_litellm_functions,
    )

    reading, written = threading.Event(), threading.Event()
    log_success = Logging.success_handler

    def held_log_success(self: Any, *args: Any, **kwargs: Any) -> Any:
        reading.wait(_WAIT_SECS)
        try:
            return log_success(self, *args, **kwargs)
        finally:
            written.set()

    monkeypatch.setattr(Logging, "success_handler", held_log_success)
    if read_live:
        monkeypatch.setattr(base, "_captured", _read_live)

    def litellms_turn() -> None:
        reading.set()
        assert written.wait(_WAIT_SECS)

    other = _HeldUntilRead()
    other.turn = litellms_turn
    metadata: dict[str, Any] = {"k": other, "team": "a"}
    session = _session(capture=True)
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    patch_litellm_functions(quiet=True)
    try:
        with respx.mock() as router:
            router.post("https://api.openai.com/v1/chat/completions").mock(
                return_value=httpx.Response(200, json=COMPLETION)
            )
            response = litellm.completion(
                model=OPENAI_MODEL,
                messages=[{"role": "user", "content": "hi"}],
                metadata=metadata,
                client=openai.OpenAI(api_key="k", max_retries=0),
            )
    finally:
        reading.set()
        unpatch_litellm_functions()
    assert written.wait(_WAIT_SECS)
    # The premise: litellm wrote into the dict the caller passed.
    assert "hidden_params" in metadata
    assert response.choices[0].message.content == "Hello"
    post_calls = [e for e in _events(session) if e["event_type"] == "post_call"]
    faults = [r.getMessage() for r in caplog.records if r.name == base._log.name]
    if read_live:
        assert other.turns
        assert post_calls == []
        (fault,) = faults
        assert without_place(fault) == "Failed to post post_call (RuntimeError)"
        return
    # Content capture stores no metadata, so the sensor does not read it.
    assert other.turns == 0
    assert faults == []
    (post_call,) = post_calls
    assert post_call["content"]["messages"] == [{"role": "user", "content": "hi"}]


def test_an_argument_content_capture_does_not_store_is_not_read() -> None:
    """A mapping of the caller's own class runs the caller's code when it is
    read, so one in an argument nothing is stored of is left alone."""

    class _Unread(collections.abc.Mapping):  # type: ignore[type-arg]
        def __getitem__(self, key: str) -> Any:
            raise AssertionError("read")

        def __iter__(self) -> Any:
            raise AssertionError("read")

        def __len__(self) -> int:
            raise AssertionError("read")

    session = _session(capture=True)
    response = types.SimpleNamespace(model=OPENAI_MODEL)
    messages = [{"role": "user", "content": "hi"}]
    kwargs = {"model": OPENAI_MODEL, "messages": messages, "extra_body": {"k": _Unread()}}
    result = base.call(
        lambda **_kwargs: response, kwargs, session, OpenAIProvider(capture_prompts=True)
    )
    assert result is response
    (post_call,) = [e for e in _events(session) if e["event_type"] == "post_call"]
    assert post_call["content"]["messages"] == messages
