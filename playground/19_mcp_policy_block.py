"""MCP Protection Policy -- block enforcement.

Provisions a flavor policy: deny entry with ``enforcement=block``.
Opens an MCP ClientSession, calls a tool, expects:

  - ``policy_mcp_block`` event lands with the expected payload.
  - ``flightdeck.MCPPolicyBlocked`` exception raised at call time.

The server's command refers to an environment variable, and so does the
policy entry: they match, and the event shows the reference, never the
value. A second entry denies a server that runs in this process, which
has no command and is known by the name it reports.

Real API keys are NOT required -- the policy decision fires
client-side at ``call_tool`` invocation time. The block path
synchronously flushes the event queue before raising so the block
event arrives at the dashboard before the agent sees the failure.

Rule 40d: self-skips (exit 2) when the dev stack isn't reachable.
Rule 40a.A / 40a.B: declared flavor + ``capture_prompts=True``
defaults via ``init_sensor``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager

try:
    import mcp
    import mcp.client.stdio as _mcp_stdio
    from mcp.client.session import ClientSession
except ImportError:
    print("SKIP: pip install mcp to run this example")
    sys.exit(2)

import flightdeck_sensor

from _helpers import (
    API_TOKEN,
    API_URL,
    fetch_events_for_session,
    init_sensor,
    mcp_server_params,
    print_result,
    wait_for_dev_stack,
)


def _admin_headers(content_type: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def provision_flavor_policy(flavor: str, body: dict) -> None:
    """Idempotent: delete any prior flavor policy then POST a fresh
    one with the supplied entries. The DELETE is best-effort (404 is
    fine when nothing existed before)."""
    delete_req = urllib.request.Request(
        f"{API_URL}/v1/mcp-policies/{flavor}",
        headers=_admin_headers(),
        method="DELETE",
    )
    try:
        urllib.request.urlopen(delete_req, timeout=2)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise

    post_req = urllib.request.Request(
        f"{API_URL}/v1/mcp-policies/{flavor}",
        data=json.dumps(body).encode(),
        headers=_admin_headers(content_type="application/json"),
        method="POST",
    )
    with urllib.request.urlopen(post_req, timeout=3) as resp:
        if resp.status not in (200, 201):
            raise RuntimeError(f"unexpected status {resp.status}")


# Stands for a secret an agent hands its server through the environment.
KEY_VARIABLE = "FLIGHTDECK_PLAYGROUND_MCP_KEY"
KEY_VALUE = f"playground-key-{uuid.uuid4().hex}"


@asynccontextmanager
async def in_process_session():
    """A session with the reference server running in this process."""
    from _mcp_reference_server import mcp_server

    if hasattr(mcp, "Client"):  # mcp 2.x
        async with mcp.Client(mcp_server) as client:
            yield client
        return
    from mcp.shared.memory import create_connected_server_and_client_session

    async with create_connected_server_and_client_session(mcp_server._mcp_server) as session:
        yield session


async def refused_call(session) -> flightdeck_sensor.MCPPolicyBlocked | None:
    try:
        await session.call_tool("echo", {"text": "hi"})
    except flightdeck_sensor.MCPPolicyBlocked as exc:
        return exc
    return None


async def run_demo() -> int:
    flavor = f"playground-mcp-policy-block-{uuid.uuid4().hex[:6]}"
    session_id = str(uuid.uuid4())

    # 1. Compute the canonical URL the sensor will see at call_tool
    # time so the provisioned policy entry matches byte-for-byte.
    # mcp_server_params builds StdioServerParameters with
    # command=sys.executable + args=["-m", "<module>"], and the
    # sensor's transport wrapper extracts those into a stdio URL.
    server_module = "playground._mcp_reference_server"
    os.environ[KEY_VARIABLE] = KEY_VALUE
    params = mcp_server_params(server_module)
    params.args = [*params.args, "--key", f"${{{KEY_VARIABLE}}}"]
    raw_stdio_url = " ".join([params.command, *params.args])
    # MUST match the FastMCP serverInfo.name the reference server
    # returns at initialize() (declared in _mcp_reference_server.py
    # as _SERVER_NAME). Mismatch produces a different fingerprint and
    # the policy lookup falls through to mode-default rather than
    # firing the warn.
    server_name_for_policy = "flightdeck-mcp-reference"

    # 2. Provision a flavor policy: deny+block against the matched
    # server. Flavor entry takes precedence.
    provision_flavor_policy(
        flavor,
        {
            "block_on_uncertainty": False,
            "entries": [
                {
                    "server_url": raw_stdio_url,
                    "server_name": server_name_for_policy,
                    "entry_kind": "deny",
                    "enforcement": "block",
                },
                {
                    "server_url": f"named://unidentified/{server_name_for_policy}",
                    "server_name": "in-process reference",
                    "entry_kind": "deny",
                    "enforcement": "block",
                },
            ],
        },
    )

    # 2. Init sensor with the provisioned flavor; preflight will
    # populate the MCP policy cache from the control plane.
    init_sensor(session_id, flavor=flavor)

    flightdeck_sensor.patch(quiet=True)

    # 3. Open an MCP session against the reference server and call
    # a tool. The MCP server-side ``initialize`` response carries
    # ``serverInfo.name``; mcp_server_params builds the stdio
    # transport whose URL marker matches the policy entry above. The
    # sensor's call_tool wrapper hits the policy cache, finds the
    # flavor entry, decides warn → POLICY_MCP_BLOCK emits and the
    # tool call proceeds.
    async with _mcp_stdio.stdio_client(params) as (read, write):  # noqa: SIM117
        async with ClientSession(read, write) as session:
            await session.initialize()
            blocked_exc = await refused_call(session)
    async with in_process_session() as session:
        in_process_exc = await refused_call(session)
    assert blocked_exc is not None, "expected MCPPolicyBlocked to be raised"
    assert in_process_exc is not None, "the in-process server was not blocked"
    assert blocked_exc.fingerprint, "fingerprint missing on exception"
    assert blocked_exc.decision_path == "flavor_entry", (
        f"unexpected decision_path: {blocked_exc.decision_path}"
    )

    flightdeck_sensor.unpatch()
    flightdeck_sensor.teardown()

    # 4. Verify the block events landed via the events query API: one
    # per server, and session_end, which is sent after them.
    events = fetch_events_for_session(
        session_id,
        expect_event_types=["session_start", "policy_mcp_block", "session_end"],
    )
    block_events = [e for e in events if e.get("event_type") == "policy_mcp_block"]
    addresses = [(e.get("payload") or {}).get("server_url") for e in block_events]
    assert addresses == [
        f"stdio://{raw_stdio_url}",
        f"named://unidentified/{server_name_for_policy}",
    ], f"unexpected server addresses: {addresses}"
    assert KEY_VALUE not in json.dumps(events), "the variable's value left the process"

    payload = block_events[0].get("payload") or {}
    assert payload.get("decision_path") in (
        "flavor_entry",
        "global_entry",
        "mode_default",
    ), f"missing decision_path: {payload}"
    assert payload.get("server_name") == server_name_for_policy
    assert (
        block_events[0].get("tool_name") == "echo"
        or block_events[0].get("payload", {}).get("tool_name") == "echo"
    )
    return 0


def main() -> int:
    try:
        wait_for_dev_stack()
    except RuntimeError as exc:
        print_result("mcp-policy-block", False, 0, str(exc))
        return 2
    t0 = time.monotonic()
    try:
        rc = asyncio.run(run_demo())
        duration_ms = int((time.monotonic() - t0) * 1000)
        print_result(
            "mcp-policy-block",
            rc == 0,
            duration_ms,
            "policy_mcp_block landed for both servers; no secret in an address",
        )
        return rc
    except AssertionError as exc:
        duration_ms = int((time.monotonic() - t0) * 1000)
        print_result("mcp-policy-block", False, duration_ms, str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
