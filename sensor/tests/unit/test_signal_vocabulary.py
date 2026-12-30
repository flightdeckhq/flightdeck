"""The sensor's session signals against the shared list.

``tests/fixtures/session_signals.json`` names every signal the product
sends and which carry a tool's input. The worker's capture gate, the
Claude Code plugin and the OTLP dialects are tested against the same
file, so a signal the sensor adds is classified there before it ships.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from flightdeck_sensor.core import session as session_module
from flightdeck_sensor.core.session import GuardrailKind, Session
from flightdeck_sensor.core.types import SensorConfig
from flightdeck_sensor.interceptor import claude_agent_sdk as sdk_mod
from flightdeck_sensor.transport.client import ControlPlaneClient

from ._sent_signals import SentSignals

_VOCABULARY = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "session_signals.json"
_PACKAGE = Path(session_module.__file__).resolve().parents[1]
# The module that names a signal, and the source the list has for it.
_SOURCES = {
    "core/session.py": "sensor",
    "interceptor/claude_agent_sdk.py": "sensor_claude_agent_sdk",
}
_MARK = "captured-content-mark"


def _signals() -> dict[str, dict[str, Any]]:
    signals: dict[str, dict[str, Any]] = json.loads(_VOCABULARY.read_text(encoding="utf-8"))[
        "signals"
    ]
    return signals


def _listed(source: str) -> dict[str, set[str]]:
    """The signals of a source, each with its keys."""
    return {
        name: set(entry["sources"][source])
        for name, entry in _signals().items()
        if source in entry["sources"]
    }


def _session(event_queue: Any = None) -> tuple[Session, MagicMock]:
    config = SensorConfig(
        server="http://localhost:9999",
        token="tok",
        agent_id="44444444-4444-4444-4444-444444444444",
        agent_name="signal-vocabulary",
        user_name="tester",
        hostname="host1",
        client_type="flightdeck_sensor",
        agent_flavor="playground-test",
        agent_type="coding",
        session_id="11111111-1111-4111-8111-111111111111",
        capture_prompts=True,
        quiet=True,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    return Session(config=config, client=client, event_queue=event_queue), client


def test_the_signals_the_sensor_sends_are_the_listed_ones() -> None:
    found = SentSignals(
        {
            path.relative_to(_PACKAGE).as_posix(): path.read_text(encoding="utf-8")
            for path in _PACKAGE.rglob("*.py")
        }
    )
    assert found.unread == [], "a signal is sent here under a name this test cannot read"
    assert set(found.sent) == set(_SOURCES), "every module that names a signal has a source"
    for path, source in _SOURCES.items():
        assert found.sent[path] == set(_listed(source)), source

    sources = {source for entry in _signals().values() for source in entry["sources"]}
    assert {s for s in sources if s.startswith("sensor")} == set(_SOURCES.values())


_POSTER = """
class Run:
    def _signal(self, signal, data):
        self._post(self._event("session_signal", signal=signal, signal_data=data))
"""


@pytest.mark.parametrize(
    ("code", "sent"),
    [
        ('def f(run): run._signal("a", {})', {"a"}),
        ('def f(run): run._signal(data={}, signal="a")', {"a"}),
        ('NAME = "a"\ndef f(run): run._signal(NAME, {})', {"a"}),
        (
            "from flightdeck_sensor.names import NAME as N\ndef f(run): run._signal(N, {})",
            {"imported"},
        ),
        ('def g(run, s): run._signal(s, {})\ndef f(run): g(run, "a"); g(run, s="b")', {"a", "b"}),
        ('def f(build): build(EventType.SESSION_SIGNAL, signal="a")', {"a"}),
        ('def f(build): build(event_type="session_signal", signal="a")', {"a"}),
        # Nothing here is a signal.
        ('def f(log): log("a", signal="b")', set()),
    ],
)
def test_a_signals_name_is_read_from_the_call(code: str, sent: set[str]) -> None:
    found = SentSignals(
        {"run.py": _POSTER, "names.py": 'NAME = "imported"', "interceptor/new.py": code}
    )
    assert (found.sent.get("interceptor/new.py", set()), found.unread) == (sent, [])


@pytest.mark.parametrize(
    "code",
    [
        'def f(run, kind): name = "a" + kind; run._signal(name, {})',
        'def f(run, kind): run._signal(f"a_{kind}", {})',
        'NAME = "a"\nNAME = "b"\ndef f(run): run._signal(NAME, {})',
        'NAME = "a"\ndef f(run):\n    for NAME in names(): run._signal(NAME, {})',
        "from elsewhere import NAME\ndef f(run): run._signal(NAME, {})",
        "def f(run, args): run._signal(*args)",
        "def f(run, fields): run._signal(**fields)",
        "def f(run): send = run._signal",
        'def f(run): getattr(run, "_signal")("a", {})',
        'def f(post): post({"event_type": "session_signal", "signal": "a"})',
        'KIND = "session_signal"',
    ],
)
def test_a_signal_whose_name_cannot_be_read_is_reported(code: str) -> None:
    found = SentSignals({"run.py": _POSTER, "interceptor/new.py": code})
    assert found.sent == {}
    assert [place.split(":")[0] for place in found.unread] == ["interceptor/new.py"]


def test_each_signal_of_the_session_sends_the_listed_keys_and_no_tool_input() -> None:
    session, client = _session()

    session.emit_agent_handoff(from_agent="triage_agent", to_agent="weather_agent")
    session.emit_guardrail_tripwire(guardrail="pii", kind=GuardrailKind.TOOL_INPUT, agent="triage")

    posted = [call.args[0] for call in client.post_event.call_args_list]
    listed = _listed("sensor")
    assert {p["signal"]: set(p["signal_data"]) for p in posted} == listed
    assert not any(_signals()[name]["tool_input"] for name in listed)


def test_each_signal_of_the_agent_sdk_interceptor_sends_the_listed_keys_and_no_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run whose messages have every field a signal is filled from, and a
    mark in each field that holds a tool's input or free text."""
    if not sdk_mod._ensure_imported():
        pytest.skip("claude-agent-sdk not installed")
    sdk = sdk_mod._sdk
    # Every key the code names, also one this run has no value for, which
    # is left out of the event.
    named: dict[str, set[str]] = {}
    send = sdk_mod.SdkRun._signal

    def record(self: Any, signal: str, data: dict[str, Any], **fields: Any) -> None:
        named.setdefault(signal, set()).update(data)
        send(self, signal, data, **fields)

    monkeypatch.setattr(sdk_mod.SdkRun, "_signal", record)
    queue = MagicMock()
    session, _ = _session(event_queue=queue)
    sdk_session = "7d6a4c1e-2b3f-4a5b-9c8d-0e1f2a3b4c5d"
    refused = {"tool_name": "mcp__files__read", "tool_use_id": "t1"}

    run = sdk_mod.SdkRun(session, env={})
    for message in [
        sdk.SystemMessage(
            subtype="init", data={"session_id": sdk_session, "apiKeySource": "ANTHROPIC_API_KEY"}
        ),
        sdk.SystemMessage(
            subtype="compact_boundary",
            data={
                "compact_metadata": {"trigger": "auto", "pre_tokens": 9, "summary": _MARK},
                "summary": _MARK,
            },
        ),
        sdk.SystemMessage(
            subtype="permission_denied",
            data={
                **refused,
                "decision_reason_type": "rule",
                "decision_reason": _MARK,
                "message": _MARK,
                "tool_input": {"path": _MARK},
            },
        ),
        sdk.ResultMessage(
            subtype="success",
            duration_ms=20,
            duration_api_ms=10,
            is_error=True,
            num_turns=1,
            session_id=sdk_session,
            stop_reason="end_turn",
            total_cost_usd=0.25,
            result=_MARK,
            structured_output={"answer": _MARK},
            errors=[_MARK],
            model_usage={"claude-sonnet-4-6": {"costBasis": "list"}},
            permission_denials=[{**refused, "tool_input": {"path": _MARK}}],
            api_error_status=529,
            terminal_reason="api_error",
            origin={"kind": "task-notification", "summary": _MARK},
        ),
    ]:
        run.on_message(message)

    events = [call.args[0] for call in queue.enqueue.call_args_list]
    signals = [e for e in events if e["event_type"] == "session_signal"]
    listed = _listed("sensor_claude_agent_sdk")
    assert {s["signal"]: set(s["signal_data"]) for s in signals} == listed
    assert named == listed
    assert _MARK not in repr(signals)
