"""A CrewAI agent's tools land with how they ended.

The real sensor (``flightdeck_sensor.init`` + ``patch``) wraps a real crew
on CrewAI's own OpenAI provider, with the OpenAI API mocked at the network
boundary (respx), against the stack under test. The test reads the stored
rows: one ``tool_call`` per call the model asked for, on the sensor's
session, with how long its tool ran and, for the one that raised, with the
exception's class, the texts only with capture on; the agent's turn is a
child session, as without tools.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import respx

import flightdeck_sensor

from .conftest import (
    INGESTION_URL,
    TOKEN,
    delete_flavor_data,
    query_rows,
    sessions_ended,
    wait_until,
)
from .test_sensor_e2e import _force_reset_sensor

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

OPENAI_URL = "https://api.openai.com/v1"
MODEL = "gpt-4o-mini"
# Time for the worker to write the sensor's events.
STORED_TIMEOUT_SECS = 20.0


def _completion(message: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-it",
            "object": "chat.completion",
            "created": 1,
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None, **message},
                    "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
        },
    )


def _call(tool_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(arguments)}
    return {"id": tool_id, "type": "function", "function": function}


@pytest.fixture
def flavor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[str]:
    pytest.importorskip("crewai")
    # CrewAI's own telemetry and its store stay out of the test.
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("CREWAI_TRACING_ENABLED", "false")
    monkeypatch.setenv("CREWAI_STORAGE_DIR", str(tmp_path))
    name = f"test-sensor-crewai-{uuid.uuid4().hex[:10]}"
    _force_reset_sensor()
    os.environ["AGENT_FLAVOR"] = name
    try:
        yield name
    finally:
        os.environ.pop("AGENT_FLAVOR", None)
        with contextlib.suppress(Exception):
            flightdeck_sensor.teardown()
        _force_reset_sensor()
        delete_flavor_data(name)


@pytest.mark.parametrize("capture_prompts", [True, False], ids=["capture", "no_capture"])
def test_an_agents_tools_store_their_time_and_their_failure(
    flavor: str, capture_prompts: bool
) -> None:
    from crewai import LLM, Agent, Crew, Task
    from crewai.tools import tool

    root = str(uuid.uuid4())
    flightdeck_sensor.init(
        server=INGESTION_URL,
        token=TOKEN,
        session_id=root,
        agent_type="coding",
        capture_prompts=capture_prompts,
        quiet=True,
    )
    flightdeck_sensor.patch(
        providers=[flightdeck_sensor.Provider.OPENAI, flightdeck_sensor.Provider.CREWAI],
        quiet=True,
    )

    @tool("find_order")
    def find_order(order: str) -> str:
        """Find an order."""
        raise LookupError(f"no order {order}")

    @tool("count_orders")
    def count_orders() -> str:
        """Count the orders."""
        time.sleep(0.05)
        return "forty-two"

    clerk = Agent(
        role="Clerk",
        goal="Find orders.",
        backstory="A clerk.",
        tools=[find_order, count_orders],
        llm=LLM(model=f"openai/{MODEL}", api_key="test-key"),
        verbose=False,
    )
    task = Task(description="Find it.", expected_output="A sentence.", agent=clerk)
    asked = [_call("call_1", "find_order", {"order": "A-17"}), _call("call_2", "count_orders", {})]
    with respx.mock(base_url=OPENAI_URL, assert_all_called=False) as router:
        router.post("/chat/completions").mock(
            side_effect=[
                _completion({"tool_calls": asked}),
                _completion({"content": "There is none."}),
            ]
        )
        # CrewAI asks how long a prompt is before it sends it.
        router.post("/responses/input_tokens").mock(
            return_value=httpx.Response(
                200, json={"object": "response.input_tokens", "input_tokens": 50}
            )
        )
        answer = str(Crew(agents=[clerk], tasks=[task], verbose=False).kickoff())
    assert answer == "There is none."
    flightdeck_sensor.teardown()
    wait_until(
        lambda: sessions_ended(flavor, 2), timeout=STORED_TIMEOUT_SECS, msg="both sessions ended"
    )

    def stored() -> list[dict[str, Any]]:
        return query_rows(
            "SELECT e.session_id::text, e.tool_name, e.latency_ms, e.has_content, e.payload,"
            " c.tool_output"
            " FROM events e LEFT JOIN event_content c ON c.event_id = e.id"
            " WHERE e.flavor = :'flavor' AND e.event_type = 'tool_call'",
            flavor=flavor,
        )

    def landed() -> bool:
        rows = stored()
        return len(rows) >= 2 and all(r["tool_output"] for r in rows if r["has_content"])

    wait_until(landed, timeout=STORED_TIMEOUT_SECS, msg="both tool calls stored")
    rows = stored()
    assert len(rows) == 2
    calls = {r["tool_name"]: r for r in rows}
    for call in rows:
        assert call["session_id"] == root
        assert call["payload"]["duration_ms"] == call["latency_ms"] >= 0
        assert call["has_content"] is capture_prompts
    assert calls["count_orders"]["latency_ms"] >= 50
    assert "error" not in calls["count_orders"]["payload"]
    assert calls["find_order"]["payload"]["error"] == {
        "error_type": "other",
        "error_class": "LookupError",
        "message": "no order A-17" if capture_prompts else "<redacted>",
    }
    if capture_prompts:
        assert calls["count_orders"]["tool_output"] == "forty-two"
        assert "no order A-17" in calls["find_order"]["tool_output"]
    else:
        payloads = query_rows("SELECT payload FROM events WHERE flavor = :'flavor'", flavor=flavor)
        assert "A-17" not in json.dumps(payloads)
