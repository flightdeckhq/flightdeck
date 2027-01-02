"""Seed a run of thousands of events through the ingestion API.

By default one run with more events than one ``GET /v1/events`` page holds,
for the event deep-link spec (T146). The run gets a ``session_start``, ``count`` tool calls half a second
apart ending a minute ago, and last, dated now, one tool call named
``needle``: the run's newest event, which a lookup that read only the
run's oldest 2,000 events never reached. Events go up on a small thread
pool, so 2,100 of them take seconds. Prints the session id.

For the spec that uses the Fleet page while such a burst is stored (T225),
``--runs`` shares the calls among that many runs of the agent, which the
worker stores side by side, and prints a session id per run; the needle
goes to the first. ``--agent-name`` and ``--host`` name the spec's own
agent and the host its runs are removed by.

Usage: seed_long_run.py <needle tool name> [count] [--runs N]
                        [--agent-name NAME] [--host HOST]
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.shared.fixtures import make_event, post_event  # noqa: E402

AGENT_NAME = "e2e-test-long-run"
FLAVOR = "e2e-long-run"
# Spacing between the bulk calls, and the gap before the needle.
STEP_SEC = 0.5
NEEDLE_LEAD_SEC = 60.0
# Enough parallel posts to seed 2,100 events in seconds without
# swamping the dev stack's ingestion.
POST_WORKERS = 16


def iso(t: float) -> str:
    """An ISO timestamp with milliseconds."""
    return (
        time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t))
        + f".{int(t * 1000) % 1000:03d}Z"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("needle")
    parser.add_argument("count", type=int, nargs="?", default=2100)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--agent-name", default=AGENT_NAME)
    parser.add_argument("--host")
    args = parser.parse_args()

    sids = [str(uuid.uuid4()) for _ in range(args.runs)]
    identity = {
        "agent_type": "production",
        "client_type": "flightdeck_sensor",
        "user": "e2e-runner",
        "hostname": args.host or "e2e-host-long-run",
        "agent_name": args.agent_name,
        **({"host": args.host} if args.host else {}),
    }
    now = time.time()
    first = now - NEEDLE_LEAD_SEC - args.count * STEP_SEC

    def post(sid: str, event_type: str, at: float, **fields: str) -> None:
        post_event(
            make_event(sid, FLAVOR, event_type, timestamp=iso(at), **fields, **identity)
        )

    def call(i: int) -> None:
        sid = sids[i % len(sids)]
        at = first + i * STEP_SEC
        post(sid, "tool_call", at, tool_name="e2e-long-run-step")

    for sid in sids:
        post(sid, "session_start", first - 1)
    with ThreadPoolExecutor(max_workers=POST_WORKERS) as pool:
        list(pool.map(call, range(args.count)))
    post(sids[0], "tool_call", now, tool_name=args.needle)
    print("\n".join(sids))


if __name__ == "__main__":
    main()
