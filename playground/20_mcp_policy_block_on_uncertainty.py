"""MCP Protection Policy -- block-on-uncertainty failsafe.

Exercises the operator failsafe path: control plane unreachable
+ ``init(mcp_block_on_uncertainty=True)``. The sensor's preflight
fails (cannot fetch policy), the cache stays empty, and unmatched
URLs in mode-default fall-through resolve to **block** instead of
allow. ``decision_path="mode_default"`` and ``scope="local_failsafe"``
attribute the block to the local override.

Why this matters: a paranoid deployment doesn't fall open silently
when the control plane has a hiccup. The default is fail-open per
Rule 28; opt-in via the kwarg trades availability for a tighter
security boundary.

Only the API address is dead: events still go to the configured
server's ingestion, as in a split deployment whose API is down, so the
script also checks that the block landed there as a
``policy_mcp_block`` event. The MCP reference server runs locally so
call_tool can reach the wrapper.

Rule 40d: self-skips (exit 2) when the dev stack isn't reachable.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid

try:
    import mcp.client.stdio as _mcp_stdio
    from mcp.client.session import ClientSession
except ImportError:
    print("SKIP: pip install mcp to run this example")
    sys.exit(2)

import flightdeck_sensor

from _helpers import (
    fetch_events_for_session,
    init_sensor,
    mcp_server_params,
    print_result,
    wait_for_dev_stack,
)

# Port 9 (discard) has no listener on a developer machine, so the policy
# fetch is refused at once.
DEAD_API_URL = "http://127.0.0.1:9/api"


async def run_demo() -> int:
    flavor = f"playground-mcp-bou-{uuid.uuid4().hex[:6]}"
    session_id = str(uuid.uuid4())
    server_module = "playground._mcp_reference_server"

    # The preflight policy fetch goes to a dead address and fails. The
    # variable would win over the argument, so it is dropped here; the
    # helper resolved the address this script reads events from when it
    # was imported.
    os.environ.pop("FLIGHTDECK_API_URL", None)
    init_sensor(
        session_id,
        flavor=flavor,
        api_url=DEAD_API_URL,
        mcp_block_on_uncertainty=True,
    )

    flightdeck_sensor.patch(quiet=True)

    blocked_exc: flightdeck_sensor.MCPPolicyBlocked | None = None
    params = mcp_server_params(server_module)
    async with _mcp_stdio.stdio_client(params) as (read, write):  # noqa: SIM117
        async with ClientSession(read, write) as session:
            await session.initialize()
            try:
                await session.call_tool("echo", arguments={"text": "hi"})
            except flightdeck_sensor.MCPPolicyBlocked as exc:
                blocked_exc = exc

    flightdeck_sensor.unpatch()
    flightdeck_sensor.teardown()

    assert blocked_exc is not None, "block-on-uncertainty failsafe did not fire"
    assert blocked_exc.decision_path == "mode_default", (
        f"expected mode_default, got {blocked_exc.decision_path}"
    )

    events = fetch_events_for_session(
        session_id,
        expect_event_types=["session_start", "policy_mcp_block"],
    )
    blocks = [e for e in events if e.get("event_type") == "policy_mcp_block"]
    assert len(blocks) == 1, (
        f"expected one policy_mcp_block event, got {[e.get('event_type') for e in events]}"
    )
    decision = (blocks[0].get("payload") or {}).get("policy_decision") or {}
    attribution = (decision.get("policy_id"), decision.get("scope"), decision.get("decision_path"))
    assert attribution == ("local", "local_failsafe", "mode_default"), (
        f"unexpected attribution on the stored block: {decision}"
    )
    return 0


def main() -> int:
    try:
        wait_for_dev_stack()
    except RuntimeError as exc:
        print_result("mcp-policy-block-on-uncertainty", False, 0, str(exc))
        return 2
    t0 = time.monotonic()
    try:
        rc = asyncio.run(run_demo())
        duration_ms = int((time.monotonic() - t0) * 1000)
        print_result(
            "mcp-policy-block-on-uncertainty",
            rc == 0,
            duration_ms,
            "MCPPolicyBlocked raised with no policy fetched; policy_mcp_block landed",
        )
        return rc
    except AssertionError as exc:
        duration_ms = int((time.monotonic() - t0) * 1000)
        print_result(
            "mcp-policy-block-on-uncertainty",
            False,
            duration_ms,
            str(exc),
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
