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

from flightdeck_sensor.core import session as session_module
from flightdeck_sensor.core.session import GuardrailKind, Session
from flightdeck_sensor.core.types import SensorConfig
from flightdeck_sensor.transport.client import ControlPlaneClient

_VOCABULARY = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "session_signals.json"


def _listed() -> dict[str, dict[str, Any]]:
    signals = json.loads(_VOCABULARY.read_text(encoding="utf-8"))["signals"]
    return {name: entry for name, entry in signals.items() if "sensor" in entry["sources"]}


def test_the_sensors_signal_names_are_the_listed_ones() -> None:
    named = {
        value
        for name, value in vars(session_module).items()
        if name.startswith("SIGNAL_") and isinstance(value, str)
    }
    assert named == set(_listed())


def test_each_signal_sends_the_listed_keys_and_no_tool_input() -> None:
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
    session = Session(config=config, client=client)

    session.emit_agent_handoff(from_agent="triage_agent", to_agent="weather_agent")
    session.emit_guardrail_tripwire(guardrail="pii", kind=GuardrailKind.TOOL_INPUT, agent="triage")

    posted = [call.args[0] for call in client.post_event.call_args_list]
    listed = _listed()
    assert {p["signal"]: set(p["signal_data"]) for p in posted} == {
        name: set(entry["sources"]["sensor"]) for name, entry in listed.items()
    }
    assert not any(entry["tool_input"] for entry in listed.values())
