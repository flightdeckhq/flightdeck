"""The ``tool_call`` of a tool the framework runs, kept until it has run
(``flightdeck_sensor.core.tool_runs``), apart from any framework.

The calls come from a model response through the interceptor base, as they
do in an application; the wraps' own tests drive the frameworks.
"""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from flightdeck_sensor.core import tool_runs
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.core.tool_runs import MAX_ERROR_CHARS, ToolRuns
from flightdeck_sensor.core.types import SensorConfig
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.providers.openai import OpenAIProvider
from flightdeck_sensor.transport.client import ControlPlaneClient

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = "11111111-1111-4111-8111-111111111111"
MODEL = "gpt-4.1-nano"


def _session(*, capture_prompts: bool = True) -> Session:
    config = SensorConfig(
        server="http://localhost:4000/ingest",
        token="tok",
        agent_id="44444444-4444-4444-4444-444444444444",
        agent_name="tools",
        user_name="tester",
        hostname="host1",
        client_type="flightdeck_sensor",
        agent_flavor="playground-test",
        agent_type="coding",
        session_id=ROOT,
        capture_prompts=capture_prompts,
        quiet=True,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    session = Session(config=config, client=client, event_queue=MagicMock())
    session.policy = PolicyCache(token_limit=None, block_at_pct=100)
    return session


class _Clock:
    """Stands in for ``time`` in the keeper: a tool takes as long as the
    test says."""

    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(tool_runs, "time", clock)
    return clock


def _tool_calls(session: Session) -> list[dict[str, Any]]:
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    return [
        c.args[0] for c in queue.enqueue.call_args_list if c.args[0]["event_type"] == "tool_call"
    ]


def _respond(session: Session, *calls: tuple[str, str]) -> None:
    """A model response asking for tools, each an (id, name), goes through
    the interceptor base."""
    from openai.types.chat import ChatCompletion

    response = ChatCompletion.model_validate(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": tool_id,
                                "type": "function",
                                "function": {"name": name, "arguments": '{"city": "Paris"}'},
                            }
                            for tool_id, name in calls
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )
    base._post_call(session, OpenAIProvider(), response, estimated=0, latency_ms=1)


def _asked(
    session: Session, *calls: tuple[str, str], runs: Callable[[str], bool] | None = None
) -> ToolRuns:
    """A framework run whose model asked for ``calls``."""
    kept = ToolRuns(session, runs or (lambda _name: True))
    token = kept.enter()
    try:
        _respond(session, *calls)
    finally:
        kept.leave(token)
    return kept


def test_a_call_is_sent_once_when_its_tool_has_ended(clock: _Clock) -> None:
    session = _session()
    runs = _asked(session, ("c1", "get_weather"))
    assert _tool_calls(session) == []

    runs.started("c1")
    clock.now += 30.25
    runs.finished("c1", "sunny")
    runs.finished("c1", "sunny")
    runs.close()

    (call,) = _tool_calls(session)
    assert call["tool_name"] == "get_weather"
    assert call["model"] == MODEL
    assert call["duration_ms"] == call["latency_ms"] == 30_250
    assert "error" not in call
    assert call["content"]["tool_input"] == {"city": "Paris"}
    assert call["content"]["tool_output"] == "sunny"


def test_a_failed_tool_says_how_it_failed_and_what_the_model_got(clock: _Clock) -> None:
    session = _session()
    runs = _asked(session, ("c1", "get_weather"))
    runs.started("c1")
    clock.now += 1.5
    runs.failed("c1", ValueError("no such city"))
    # The framework then takes its time to word the error for the model.
    clock.now += 9.0
    runs.finished("c1", "An error occurred: no such city")

    (call,) = _tool_calls(session)
    assert call["error"] == {
        "error_type": "other",
        "error_class": "ValueError",
        "message": "no such city",
    }
    assert call["duration_ms"] == 1500
    assert call["content"]["tool_output"] == "An error occurred: no such city"


def test_capture_off_keeps_the_class_and_the_time_alone(clock: _Clock) -> None:
    session = _session(capture_prompts=False)
    runs = _asked(session, ("c1", "get_weather"), ("c2", "get_weather"))
    runs.started("c1")
    runs.started("c2")
    clock.now += 2.0
    runs.failed("c1", ValueError("secret in the error"))
    runs.finished("c1", "secret in the answer")
    runs.finished("c2", "secret in the output")

    failed, succeeded = _tool_calls(session)
    assert failed["error"] == {
        "error_type": "other",
        "error_class": "ValueError",
        "message": REDACTED,
    }
    assert failed["duration_ms"] == succeeded["duration_ms"] == 2000
    for call in (failed, succeeded):
        assert call["has_content"] is False
        assert call["content"] is None
        assert "secret" not in json.dumps(call)
        assert "Paris" not in json.dumps(call)


def test_a_call_whose_tool_never_ends_is_sent_as_the_model_asked() -> None:
    session = _session()
    runs = _asked(session, ("c1", "slow"), ("c2", "never_started"))
    runs.started("c1")
    runs.close()

    calls = _tool_calls(session)
    assert [c["tool_name"] for c in calls] == ["slow", "never_started"]
    for call in calls:
        assert "duration_ms" not in call
        assert call["latency_ms"] is None
        assert "error" not in call
        assert call["content"]["tool_output"] is None
    # What ends later changes nothing.
    runs.finished("c1", "done")
    assert len(_tool_calls(session)) == 2


def test_a_failure_that_ends_the_run_is_sent_with_the_run() -> None:
    session = _session()
    runs = _asked(session, ("c1", "broken"))
    runs.started("c1")
    runs.failed("c1", KeyError("k"))
    assert _tool_calls(session) == []
    runs.close()
    (call,) = _tool_calls(session)
    assert call["error"]["error_class"] == "KeyError"
    assert call["duration_ms"] == call["latency_ms"] >= 0


def test_a_call_the_run_cannot_follow_is_sent_at_once() -> None:
    """A tool the framework does not run, a call without an id, and a second
    call under an id already kept (some gateways number a response's calls
    alike) cannot wait for an end that would not be told apart."""
    session = _session()
    runs = _asked(
        session,
        ("c1", "web_search_call"),
        ("", "get_weather"),
        ("c2", "get_weather"),
        ("c2", "get_weather"),
        runs=lambda name: name == "get_weather",
    )
    assert [c["tool_name"] for c in _tool_calls(session)] == [
        "web_search_call",
        "get_weather",
        "get_weather",
    ]
    runs.close()
    assert len(_tool_calls(session)) == 4


def test_a_run_that_cannot_say_what_it_runs_loses_no_call() -> None:
    session = _session()

    def broken(_name: str) -> bool:
        raise RuntimeError("the framework changed")

    _asked(session, ("c1", "get_weather"), runs=broken)
    assert len(_tool_calls(session)) == 1


def test_a_closed_run_and_another_sessions_run_keep_nothing() -> None:
    session, other = _session(), _session()
    runs = ToolRuns(session, lambda _name: True)
    token = runs.enter()
    try:
        _respond(other, ("c1", "get_weather"))
        assert len(_tool_calls(other)) == 1
        runs.close()
        _respond(session, ("c1", "get_weather"))
        assert len(_tool_calls(session)) == 1
    finally:
        runs.leave(token)


def test_the_sessions_end_sends_the_calls_of_tools_still_running() -> None:
    session = _session()
    queue, client = session.event_queue, session.client
    assert isinstance(queue, MagicMock)
    assert isinstance(client, MagicMock)
    order: list[str] = []
    queue.enqueue.side_effect = lambda payload: order.append(payload["event_type"])
    queue.flush.side_effect = lambda: order.append("flush")
    client.post_event.side_effect = lambda payload: (
        order.append(payload["event_type"]) or (None, False)
    )
    runs = _asked(session, ("c1", "slow"))
    runs.started("c1")
    order.clear()

    session.end()

    assert order[:3] == ["tool_call", "flush", "session_end"]
    assert session.open_tool_runs == set()


def test_runs_in_threads_keep_their_calls_apart(clock: _Clock) -> None:
    session = _session()
    ids = [f"c{n}" for n in range(40)]
    runs = _asked(session, *((tool_id, f"tool_{tool_id}") for tool_id in ids))
    barrier = threading.Barrier(4)

    def work(mine: list[str]) -> None:
        barrier.wait()
        for tool_id in mine:
            runs.started(tool_id)
            if int(tool_id[1:]) % 2:
                runs.failed(tool_id, ValueError(tool_id))
            runs.finished(tool_id, tool_id)

    threads = [threading.Thread(target=work, args=(ids[n::4],)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    calls = {c["tool_name"]: c for c in _tool_calls(session)}
    assert len(_tool_calls(session)) == len(calls) == len(ids)
    for tool_id in ids:
        call = calls[f"tool_{tool_id}"]
        assert call["content"]["tool_output"] == tool_id
        odd = int(tool_id[1:]) % 2
        assert (call["error"]["message"] == tool_id) if odd else ("error" not in call)


@pytest.mark.parametrize(
    ("output", "stored"),
    [
        ({"temperature": 21, "tags": ("a", "b")}, {"temperature": 21, "tags": ["a", "b"]}),
        (None, None),
        (float("nan"), "nan"),
        ({1, 2} - {2}, [1]),
    ],
)
def test_an_output_of_any_type_is_stored_as_json(output: Any, stored: Any) -> None:
    session = _session()
    runs = _asked(session, ("c1", "get_weather"))
    runs.started("c1")
    runs.finished("c1", output)
    (call,) = _tool_calls(session)
    json.dumps(call, allow_nan=False)
    assert call["content"]["tool_output"] == stored


def test_an_output_that_cannot_be_written_costs_the_output_alone() -> None:
    class Unreadable:
        def __repr__(self) -> str:
            raise RuntimeError("no text")

    session = _session()
    runs = _asked(session, ("c1", "get_weather"))
    runs.started("c1")
    runs.failed("c1", ValueError("boom"))
    runs.finished("c1", Unreadable())
    (call,) = _tool_calls(session)
    assert call["error"]["error_class"] == "ValueError"
    assert call["content"]["tool_output"] is None


def test_a_long_error_is_cut_and_one_without_text_has_none() -> None:
    class Unreadable(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

    session = _session()
    runs = _asked(session, ("c1", "a"), ("c2", "b"), ("c3", "c"))
    for tool_id, error in (
        ("c1", ValueError("x" * (MAX_ERROR_CHARS + 1))),
        ("c2", ValueError()),
        ("c3", Unreadable()),
    ):
        runs.started(tool_id)
        runs.failed(tool_id, error)
        runs.finished(tool_id)
    long, silent, unreadable = (c["error"] for c in _tool_calls(session))
    assert long["message"] == "x" * MAX_ERROR_CHARS + "…"
    assert silent["message"] == ""
    assert unreadable == {
        "error_type": "other",
        "error_class": "Unreadable",
        "message": REDACTED,
    }


def test_an_error_keeps_no_credential_a_call_gave_a_hosted_tool() -> None:
    """A tool can run an agent of its own, whose failed call quotes the
    request: an earlier call's credential is taken out of the text."""
    from flightdeck_sensor.interceptor import tool_credentials

    secret = "sk-hosted-tool-credential-0123456789"
    request = {
        "input": None,
        "response": None,
        "tools": [
            {
                "type": "mcp",
                "server_label": "docs",
                "server_url": "https://docs.example/mcp",
                "authorization": secret,
            }
        ],
    }
    tool_credentials.without_tool_credentials(request)
    session = _session()
    runs = _asked(session, ("c1", "ask_expert"))
    runs.started("c1")
    runs.failed("c1", RuntimeError(f"401 for token {secret}"))
    runs.finished("c1")
    (call,) = _tool_calls(session)
    assert secret not in json.dumps(call)
    assert call["error"]["message"].startswith("401 for token ")


def test_a_fault_while_following_a_tool_never_reaches_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The wraps say how a tool goes from inside the application's own call."""
    session = _session()
    runs = _asked(session, ("c1", "get_weather"))
    runs._calls = None  # type: ignore[assignment]
    runs.started("c1")
    runs.failed("c1", ValueError("boom"))
    runs.returned("c1")
    runs.release("c1")
    runs.finished("c1", "done")
    runs.flush()
    runs.close()
    assert "follow a tool the framework runs" in caplog.text
    # Nothing was left locked.
    assert session._lock.acquire(blocking=False)
