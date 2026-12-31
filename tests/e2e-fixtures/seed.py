"""Seed canonical E2E fixtures into a running dev stack.

Runs as:

    python3 tests/e2e-fixtures/seed.py

Reads ``canonical.json`` (sibling file) and emits events to the
ingestion API with identity fields that match the agent identity vocabulary.
Session IDs derive deterministically from ``uuid5(NAMESPACE,
'flightdeck-e2e/<agent_name>/<role>')`` so each seed run addresses
the same sessions and the operation is idempotent — a repeat run
against an already-seeded DB is a no-op per session.

Used by ``dashboard/tests/e2e/globalSetup.ts`` as the Playwright
globalSetup hook and exposed to developers via ``make seed-e2e``
for fixture iteration.

Three sessions per role follow the declarative timeline in
canonical.json. For ``aged-closed`` and ``stale`` the worker stamps
``last_seen_at = NOW()`` on write, so after the event sequence
lands we back-date the session row directly via ``docker exec
psql`` — the same pattern ``test_session_states.py:269`` uses to
simulate aged sessions.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time
import urllib.error
from datetime import UTC, datetime, timezone
from typing import Any
from uuid import UUID, uuid5

# Make ``tests.shared.fixtures`` importable when the script runs
# standalone (not under pytest). Walks up two levels:
# tests/e2e-fixtures/seed.py -> tests/ -> repo root.
_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.shared.fixtures import (  # noqa: E402
    API_URL,
    INGESTION_URL,
    POSTGRES_CONTAINER,
    POSTGRES_DB,
    auth_headers,
    get_session,
    make_event,
    post_event,
    wait_for_services,
    wait_for_session_in_fleet,
)

# NAMESPACE_FLIGHTDECK mirrors sensor/flightdeck_sensor/core/agent_id.py.
# Imported verbatim here rather than re-importing the sensor module so
# seed.py stays runnable even in environments where the sensor isn't
# installed (though make_event itself pulls sensor in). Keeps the
# failure mode "import error on helper" rather than "silent fallback
# to a different namespace".
NAMESPACE_FLIGHTDECK = UUID("ee22ab58-26fc-54ef-91b4-b5c0a97f9b61")

# The OTLP fixture lives beside this script; running it as a script puts
# its directory first on sys.path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from genai_seed import seed_genai_fixtures  # noqa: E402
from otlp_seed import refresh_otlp_child_events, seed_otlp_fixture  # noqa: E402

CANONICAL_PATH = pathlib.Path(__file__).resolve().parent / "canonical.json"

# Minimum events per seeded session. Used by ``session_is_complete`` as
# the idempotency signal: a session with at least this many events is
# considered fully seeded. session_start + pre_call + post_call = 3 is
# the floor; closed sessions get +session_end (4), and every role
# emits a tool_call/tool_result pair on top so the real counts are
# 5-6.
MIN_EVENTS_FOR_COMPLETE = 3

# Seed cap: how long to wait for the worker to catch up once all
# events are posted before T_TEST starts reading the fleet.
SEED_READY_TIMEOUT_SEC = 30

# Timestamps for the ``fresh-closed-in-window`` role. Both values
# must be smaller than the swimlane's default 1-minute (60 s)
# window so the closed session's start triangle AND end square
# both land inside the visible band, AND must stay inside the
# window for the entire 30 s gap between keep-alive cycles. The
# keep-alive pins started_at = NOW − FRESH_CLOSED_STARTED_AGO_S
# on every 30 s tick; by the time the next tick fires, the value
# has drifted to NOW − (FRESH_CLOSED_STARTED_AGO_S + 30). For the
# bracket pair to render reliably, that worst-case drifted value
# must still be inside the 60 s window:
#
#     FRESH_CLOSED_STARTED_AGO_S + 30 < 60
#     FRESH_CLOSED_STARTED_AGO_S      < 30
#
# Additionally:
#
#     FRESH_CLOSED_ENDED_AGO_S < FRESH_CLOSED_STARTED_AGO_S
#
# (the run ENDED after it STARTED). FRESH_CLOSED_ENDED_AGO_S has
# the same drift concern but the constraint is trivially
# satisfied at 3 (worst case 33, still well inside the 60 s
# window).
#
# 15 / 3 gives 15 s of margin on the started_at axis (NOW − 45 s
# at worst, still 15 s inside the 60 s window). Earlier 45 / 10
# values raced the keep-alive cadence and produced intermittent
# ~15 s windows where the start triangle fell out of the visible
# domain.
FRESH_CLOSED_STARTED_AGO_S = 15
FRESH_CLOSED_ENDED_AGO_S = 3

# How far in the past the ``refresh_subagent_events`` helper pins
# each closed sub-agent fixture's most-recent event. 30 s lands the
# event inside the swimlane's default 1 m domain (so a Chrome eye-
# check sees a fresh circle immediately) while still leaving a
# comfortable margin from the wall-clock "now" line, so a slow CI
# runner's clock skew can't push the pinned event past the right-
# edge boundary between the SQL UPDATE and the dashboard's render.
SUBAGENT_REFRESH_OFFSET_SEC = 30

# Per-call timeout for the ``docker exec <POSTGRES_CONTAINER> psql``
# round-trips this script issues for state pins and timestamp
# updates. Local psql calls complete in well under 200 ms; the
# 10 s ceiling is a generous belt-and-braces guard for a stalled
# Docker Desktop daemon or an unhealthy postgres container, after
# which we want to surface the failure rather than block the
# Playwright worker indefinitely.
PSQL_EXEC_TIMEOUT_SEC = 10

# How far back ingestion accepts an event's ``occurred_at``: it
# rejects anything older than NOW() - 48 h with HTTP 400. A role's
# ``event_offset_floor_sec`` must stay inside this bound, so the
# seeder refuses a floor past it instead of posting events the API
# would drop.
INGESTION_MAX_EVENT_AGE_SEC = 48 * 60 * 60

# Gap between the fan-out coordinator's spawn event and its workers'
# first events. The connector overlay pairs a child run's first
# in-window event with the parent's latest event at or before it, and
# skips the pair when that parent event has already left the window.
# The gap is therefore the only stretch of each keep-alive cycle in
# which the window's left edge can drop a fan-out connector; one
# second keeps it to about 3% of a 30 s cycle, while the spawn still
# precedes the workers as it does in a real fan-out.
FANOUT_SPAWN_LEAD_SEC = 1

# Role-name constant for the ``fresh-subagent-in-window`` fixture.
# Excluded from ``refresh_subagent_events`` because it is already
# covered by the active-only keep-alive watchdog (T34's
# SubAgentConnector anchor that needs both endpoints emitting
# fresh events). The string also appears in the active-refresh
# block of ``seed()``; existing call sites are left as-is to
# scope this change to the new helper, but a future cleanup can
# point them at this constant too.
_ROLE_FRESH_SUBAGENT_IN_WINDOW = "fresh-subagent-in-window"


def _derive_session_id(agent_name: str, role: str) -> str:
    return str(uuid5(NAMESPACE_FLIGHTDECK, f"flightdeck-e2e/{agent_name}/{role}"))


def _shift_timestamp(offset_sec: int) -> str:
    """Return an ISO-8601 UTC timestamp ``offset_sec`` from now.

    Negative offsets point to the past. The ingestion API accepts
    past-dated event timestamps but the worker ultimately stamps
    ``last_seen_at = NOW()`` on writes (see
    workers/internal/writer/postgres.go), so for aged-closed / stale
    roles the post-seed SQL backdate is the load-bearing adjustment,
    not this.
    """
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset_sec))


def _shift_timestamp_ms(offset_sec: float) -> str:
    """``_shift_timestamp`` with millisecond precision, for events that
    must keep a distinct order inside one second."""
    at = datetime.fromtimestamp(time.time() + offset_sec, UTC)
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"


# Events the ``history_padding`` extra adds ahead of a session's later
# extras, so a later extra sits past the session's first 21 events (four
# Neighbors windows plus one) and T125's anchor is deep in its session.
HISTORY_PADDING_EVENTS = 25


# The seeded session_signal extras that carry no captured text: the two
# with their own branch below, then the ones whose fields are listed here.
SIGNALS_WITHOUT_TEXT_DATA: dict[str, dict[str, Any]] = {
    "signal_command_expanded": {
        "signal": "command_expanded",
        "signal_data": {
            "expansion_type": "slash_command",
            "command_name": "review",
            "command_source": "plugin",
        },
    },
    "signal_task_completed": {
        "signal": "task_completed",
        "signal_data": {"task_id": "e2e-task-1", "teammate_name": "e2e-tester"},
    },
    "signal_cwd_changed": {
        "signal": "cwd_changed",
        "signal_data": {"old_cwd": "/work/e2e", "new_cwd": "/work/e2e/api"},
    },
    "signal_config_changed": {
        "signal": "config_changed",
        "signal_data": {
            "source": "project_settings",
            "file_path": "/work/e2e/.claude/settings.json",
        },
    },
    "signal_teammate_idle": {
        "signal": "teammate_idle",
        "signal_data": {"teammate_name": "e2e-reviewer"},
    },
    "signal_elicitation_responded": {
        "signal": "elicitation_responded",
        "signal_data": {"mcp_server": "e2e-asker", "mode": "form", "action": "decline"},
    },
    "signal_turn_interrupted": {
        "signal": "turn_ended",
        "signal_data": {
            "outcome": "interrupted",
            "interrupted_by": "user",
            "reason": "permission_denied",
            "via": "terminal",
        },
    },
    "signal_skill_command_requested": {
        "signal": "skill_command_requested",
        "signal_data": {
            "tool_name": "Bash",
            "command_name": "pr-summary",
            "command_source": "plugin",
            "invoked_by": "user",
            "command": "gh pr diff --stat",
        },
    },
    "signal_directory_added": {
        "signal": "directory_added",
        "signal_data": {"source": "slash_command", "directory": "/work/e2e-other"},
    },
}
SIGNALS_WITHOUT_TEXT = (
    "signal_notification",
    "signal_permission_denied",
    *SIGNALS_WITHOUT_TEXT_DATA,
)


def _post_session_events(
    *,
    agent_cfg: dict[str, Any],
    session_id: str,
    role_cfg: dict[str, Any],
) -> int:
    """Emit the declarative event timeline for a single session role.

    Posts session_start first and waits for the worker to persist the
    sessions row before posting followups -- out-of-order processing
    under NATS's worker pool can land a session_end before its
    session_start, which trips the events FK constraint. The wait is
    cheap (typically <200 ms) and converts a race into a serialized
    write path.

    Each role lands session_start, a pre_call/post_call pair with
    token usage (exercises the dashboard's token columns), and a
    tool_call event carrying both tool_name/tool_input AND tool_result
    on the single payload (the system has no separate tool_result
    event type — workers/internal/processor/event.go recognises only
    session_start / session_end / heartbeat / directive_result and
    lazy-creates on pre_call/post_call/tool_call). Closed roles add
    session_end at ``ended_offset_sec``. A run-glyph lane role
    (``lane_segments``) posts its segments instead (``_post_lane_events``).

    Returns the count of events successfully posted.
    """
    if "lane_segments" in role_cfg:
        return _post_lane_events(
            agent_cfg=agent_cfg,
            session_id=session_id,
            spec=_lane_spec(session_id, role_cfg),
        )
    started = int(role_cfg["started_offset_sec"])
    ended = role_cfg["ended_offset_sec"]

    # Ingestion enforces a clock-skew bound:
    # rejects events with ``occurred_at < NOW() - 48h`` with HTTP 400.
    # Roles that backdate the session row beyond that window
    # (currently ``ancient-only`` at -9 days) emit their EVENTS at a
    # recent timestamp clamped to within the bound, then the
    # post-seed SQL backdate moves the session row's started_at /
    # ended_at columns to the declared deep-past values. The events
    # table still carries recent occurred_at values; the dashboard
    # reads ``session.started_at`` for the drawer query so
    # the ancient session shows up correctly.
    MAX_SAFE_EVENT_OFFSET = -3600  # 1h ago, well inside the 48h bound
    # A role may lift that clamp with ``event_offset_floor_sec`` so its
    # events stay inside the run's own span (fanout-worker-lost: a run
    # last seen 1 h 55 min ago must not carry events from 1 h ago).
    event_floor = int(role_cfg.get("event_offset_floor_sec", MAX_SAFE_EVENT_OFFSET))
    if event_floor < -INGESTION_MAX_EVENT_AGE_SEC:
        raise ValueError(
            f"event_offset_floor_sec={event_floor} is older than ingestion's "
            f"{INGESTION_MAX_EVENT_AGE_SEC} s bound; the API would reject the events"
        )
    event_started = max(started, event_floor)
    event_ended = max(int(ended), event_floor + 60) if ended is not None else None

    identity = {
        "agent_type": agent_cfg["agent_type"],
        "client_type": agent_cfg["client_type"],
        "user": agent_cfg["user"],
        "hostname": agent_cfg["hostname"],
        "agent_name": agent_cfg["agent_name"],
    }
    # When the role declares ``agent_role``, thread it
    # through every event so the agent_id derivation upstream
    # (fixtures.py::_identity_fields) places the child under a
    # distinct UUID from the parent. Skipped for roles without one so
    # the existing fixtures stay byte-identical.
    role_for_id = role_cfg.get("agent_role")
    if role_for_id:
        identity["agent_role"] = role_for_id
    common = {
        "host": agent_cfg["host"],
        "framework": agent_cfg["framework"],
        "model": agent_cfg["model"],
    }

    # 1. session_start, then wait for persistence.
    #
    # T25: when the role declares ``mcp_servers``, attach the
    # fingerprint list as ``context.mcp_servers`` on session_start so
    # the worker persists it into ``sessions.context`` (set-once
    # semantics — see ARCHITECTURE.md). Subsequent reads via the
    # listing's ``mcp_server_names[]`` aggregation and the detail
    # endpoint's ``context`` envelope both surface this list. Other
    # roles emit session_start without context, the baseline shape.
    session_start_kwargs: dict[str, Any] = {}
    role_mcp_servers = role_cfg.get("mcp_servers")
    if role_mcp_servers:
        session_start_kwargs["context"] = {"mcp_servers": role_mcp_servers}

    # Sub-agent linkage. When the role declares
    # ``parent_role`` + ``parent_agent``, resolve the parent's
    # session_id deterministically and stamp ``parent_session_id``
    # on session_start. The parent_session_id FK is
    # enforced; the agents-order in canonical.json guarantees the
    # parent's session lands before this child's session_start.
    parent_role_ref = role_cfg.get("parent_role")
    parent_agent_ref = role_cfg.get("parent_agent")
    if parent_role_ref and parent_agent_ref:
        session_start_kwargs["parent_session_id"] = _derive_session_id(
            parent_agent_ref,
            parent_role_ref,
        )

    # Cross-agent message capture. ``captured_input``
    # rides on session_start as ``incoming_message``; ``captured_
    # output`` rides on session_end as ``outgoing_message``. The
    # special sentinel ``"OVERFLOW"`` for captured_input synthesises
    # a >8 KiB body via the content-overflow path: ``has_content=true``
    # on the inline incoming_message + the full body in the wire-
    # level ``content`` envelope so the worker lands it in
    # event_content (and ``GET /v1/events/{id}/content`` resolves).
    captured_input = role_cfg.get("captured_input")
    if captured_input == "OVERFLOW":
        # Wire shape mirrors workers/internal/consumer/nats.go::SubagentMessage.
        # Overflow case: has_content=true + content_bytes; the
        # full body lands in event_content via the ``content``
        # envelope on the session_start payload.
        overflow_body = "OVERFLOW INPUT BODY — " + ("x" * 9000)
        session_start_kwargs["incoming_message"] = {
            "captured_at": _shift_timestamp(event_started),
            "has_content": True,
            "content_bytes": len(overflow_body),
        }
        session_start_kwargs["has_content"] = True
        session_start_kwargs["content"] = {
            "provider": "flightdeck-subagent",
            "model": agent_cfg["model"],
            "system": None,
            "messages": [],
            "tools": None,
            "response": {},
            "input": overflow_body,
            "session_id": session_id,
            "event_id": "",
            "captured_at": _shift_timestamp(event_started),
        }
    elif captured_input:
        # Inline case: ``body`` carries the framework-supplied
        # payload (string for Claude Code Task subagent prompts;
        # CrewAI / LangGraph fixtures here use strings too because
        # the canonical fixtures are operator-readable text).
        session_start_kwargs["incoming_message"] = {
            "body": captured_input,
            "captured_at": _shift_timestamp(event_started),
        }

    post_event(
        make_event(
            session_id,
            agent_cfg["flavor"],
            "session_start",
            timestamp=_shift_timestamp(event_started),
            **identity,
            **common,
            **session_start_kwargs,
        )
    )
    if wait_for_session_in_fleet(session_id, timeout=5.0) is None:
        print(
            f"  warn: {session_id[:8]} session_start did not surface in 5s; "
            f"subsequent event inserts may FK-violate",
            file=sys.stderr,
        )

    posted = 1

    # 2. pre_call / post_call pair (tokens on post).
    post_event(
        make_event(
            session_id,
            agent_cfg["flavor"],
            "pre_call",
            timestamp=_shift_timestamp(event_started + 5),
            tokens_input=240,
            tokens_used_session=240,
            **identity,
            **common,
        )
    )
    post_event(
        make_event(
            session_id,
            agent_cfg["flavor"],
            "post_call",
            timestamp=_shift_timestamp(event_started + 8),
            tokens_input=240,
            tokens_output=80,
            tokens_total=320,
            tokens_used_session=320,
            latency_ms=3100,
            **identity,
            **common,
        )
    )
    posted += 2

    # 3. tool_call carrying both input and result on one payload.
    post_event(
        make_event(
            session_id,
            agent_cfg["flavor"],
            "tool_call",
            timestamp=_shift_timestamp(event_started + 10),
            tool_name="read_file",
            tool_input={"path": "/tmp/e2e.txt"},
            tool_result={"ok": True, "bytes": 42},
            **identity,
            **common,
        )
    )
    posted += 1

    # 4. session_end for closed roles.
    if ended is not None:
        session_end_kwargs: dict[str, Any] = {}
        captured_output = role_cfg.get("captured_output")
        if captured_output:
            # outgoing_message rides on session_end. No
            # overflow case for output bodies in this fixture set;
            # all canonical outputs fit inline. Wire shape mirrors
            # workers/internal/consumer/nats.go::SubagentMessage.
            session_end_kwargs["outgoing_message"] = {
                "body": captured_output,
                "captured_at": _shift_timestamp(
                    int(event_ended) if event_ended is not None else int(ended),
                ),
            }
        post_event(
            make_event(
                session_id,
                agent_cfg["flavor"],
                "session_end",
                timestamp=_shift_timestamp(
                    int(event_ended) if event_ended is not None else int(ended)
                ),
                **identity,
                **common,
                **session_end_kwargs,
            )
        )
        posted += 1

    # 5. Extras. ``role_cfg["phase4_extras"]`` lists
    # additional event-shape strings the seeder emits on top of the
    # base timeline; canonical.json carries the per-role list. Each
    # extra is timestamped relative to ``started`` so the ordering
    # matches the role's purpose statement, and offsets stay inside
    # the role's span (active roles: positive offsets from start;
    # closed roles: between started and ended). Unknown strings
    # warn and continue so a typo doesn't abort the seed.
    extras: list[str] = list(role_cfg.get("phase4_extras") or [])
    for i, extra in enumerate(extras):
        # Offset progression: extras emit at started+12s, +14s, +16s,
        # ... so they cluster after the base tool_call (started+10s)
        # and well inside the active role's "fresh" window.
        ts = _shift_timestamp(event_started + 12 + 2 * i)
        if extra == "embeddings":
            # Embeddings calls override the agent's default chat model
            # with an embedding model -- the row's getEventDetail
            # branch reads `event.model` so the test asserts on the
            # specific embedding model name. No content captured
            # (has_content defaults to False) -- exercises T14's
            # "(content not captured)" branch.
            embed_common = {**common, "model": "text-embedding-3-small"}
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "embeddings",
                    timestamp=ts,
                    tokens_input=1024,
                    tokens_used_session=320 + 1024,
                    latency_ms=180,
                    **identity,
                    **embed_common,
                )
            )
            posted += 1
        elif extra == "embeddings_with_content_string":
            # Embedding event with capture: single-string input.
            # Exercises T14's truncated-text + expand-on-click branch
            # of EmbeddingsContentViewer.
            embed_common = {**common, "model": "text-embedding-3-small"}
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "embeddings",
                    timestamp=ts,
                    tokens_input=512,
                    tokens_used_session=320 + 512,
                    latency_ms=140,
                    has_content=True,
                    content={
                        "provider": "openai",
                        "model": "text-embedding-3-small",
                        "system": None,
                        "messages": [],
                        "tools": None,
                        "response": {},
                        "input": "phase 4 e2e seeded embedding string content for T14 capture branch",
                        "session_id": session_id,
                        "event_id": "",
                        "captured_at": "2026-04-25T00:00:00Z",
                    },
                    **identity,
                    **embed_common,
                )
            )
            posted += 1
        elif extra == "embeddings_with_content_list":
            # Embedding event with capture: list-of-strings input.
            # Exercises T14's "<N> inputs" pill + expand-to-list
            # branch of EmbeddingsContentViewer.
            embed_common = {**common, "model": "text-embedding-3-small"}
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "embeddings",
                    timestamp=ts,
                    tokens_input=384,
                    tokens_used_session=320 + 384,
                    latency_ms=160,
                    has_content=True,
                    content={
                        "provider": "openai",
                        "model": "text-embedding-3-small",
                        "system": None,
                        "messages": [],
                        "tools": None,
                        "response": {},
                        "input": [
                            "phase 4 e2e item one",
                            "phase 4 e2e item two",
                            "phase 4 e2e item three",
                        ],
                        "session_id": session_id,
                        "event_id": "",
                        "captured_at": "2026-04-25T00:00:00Z",
                    },
                    **identity,
                    **embed_common,
                )
            )
            posted += 1
        elif extra == "streaming_post_call":
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "post_call",
                    timestamp=ts,
                    tokens_input=120,
                    tokens_output=240,
                    tokens_total=360,
                    tokens_used_session=320 + 360,
                    latency_ms=4500,
                    streaming={
                        "ttft_ms": 320,
                        "chunk_count": 42,
                        "inter_chunk_ms": {"p50": 25, "p95": 80, "max": 150},
                        "final_outcome": "completed",
                        "abort_reason": None,
                    },
                    **identity,
                    **common,
                )
            )
            posted += 1
        elif extra == "streaming_post_call_aborted":
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "post_call",
                    timestamp=ts,
                    tokens_input=80,
                    tokens_output=18,
                    tokens_total=98,
                    tokens_used_session=320 + 98,
                    latency_ms=2100,
                    streaming={
                        "ttft_ms": 380,
                        "chunk_count": 7,
                        "inter_chunk_ms": {"p50": 30, "p95": 90, "max": 220},
                        "final_outcome": "aborted",
                        "abort_reason": "client_aborted",
                    },
                    **identity,
                    **common,
                )
            )
            posted += 1
        elif extra == "history_padding":
            # HISTORY_PADDING_EVENTS tool_calls 30 ms apart inside this
            # extra's slot: distinct timestamps, so their order is the
            # same on the server and in the dashboard.
            for k in range(HISTORY_PADDING_EVENTS):
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "tool_call",
                        timestamp=_shift_timestamp_ms(
                            event_started + 12 + 2 * i + k * 0.03
                        ),
                        tool_name="read_file",
                        **identity,
                        **common,
                    )
                )
                posted += 1
        elif extra in SIGNALS_WITHOUT_TEXT:
            # A Claude Code notification, an auto-mode denial, a slash
            # command, a finished task, a directory change, a settings
            # change, a declined MCP form, an interrupted turn, a skill's
            # shell command and an added directory as session_signal
            # events, seeded without their text.
            # T126 reads their feed lines.
            if extra in SIGNALS_WITHOUT_TEXT_DATA:
                signal_fields_b: dict[str, Any] = dict(SIGNALS_WITHOUT_TEXT_DATA[extra])
            elif extra == "signal_notification":
                signal_fields_b = {
                    "signal": "notification",
                    "signal_data": {"notification_type": "idle_prompt"},
                }
            else:
                signal_fields_b = {
                    "signal": "permission_denied",
                    "signal_data": {
                        "tool_name": "Bash",
                        "tool_use_id": "toolu_e2e_denied",
                        "reason": "[Irreversible Local Destruction]",
                        "command": "rm -rf /tmp/build",
                    },
                }
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "session_signal",
                    timestamp=ts,
                    **signal_fields_b,
                    **identity,
                    **{**common, "model": None},
                )
            )
            posted += 1
        elif extra in ("signal_context_compacted", "signal_model_switched"):
            # The Claude Code plugin's session_signal events. T126 reads
            # the compaction's rows and captured summary, and the model
            # switch's feed line.
            # Only a model switch carries a model: the new one.
            signal_common = {**common, "model": None}
            if extra == "signal_context_compacted":
                signal_fields: dict[str, Any] = {
                    "signal": "context_compacted",
                    "signal_data": {"trigger": "auto"},
                    "has_content": True,
                    "content": {
                        "provider": "flightdeck-signal",
                        "model": "",
                        "system": None,
                        "messages": [],
                        "tools": None,
                        "response": {
                            "compact_summary": "E2E compaction summary: the agent fixed the parser.",
                        },
                    },
                }
            else:
                signal_common = {**common, "model": "claude-opus-4-7"}
                signal_fields = {
                    "signal": "model_switched",
                    "signal_data": {
                        "from_model": "claude-sonnet-4-5",
                        "to_model": "claude-opus-4-7",
                        "requested_model": "opus",
                        "source": "command",
                        "context_tokens": 182340,
                        "prompt_cache_warm": True,
                        "cache_ttl": "5m",
                        "estimated_cache_write_usd": 1.1396,
                        "pricing": "catalog",
                    },
                }
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "session_signal",
                    timestamp=ts,
                    **signal_fields,
                    **identity,
                    **signal_common,
                )
            )
            posted += 1
        elif extra == "mcp_policy_user_remembered":
            # The Claude Code plugin's remembered MCP approval, with the
            # permission mode the session was in. T124 reads its feed
            # line and drawer rows.
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "mcp_policy_user_remembered",
                    timestamp=ts,
                    fingerprint="e2e0remembered01",
                    server_url_canonical="https://mcp.e2e.example/remembered",
                    server_name="e2e-remembered-server",
                    decided_at=ts,
                    permission_mode="bypassPermissions",
                    **identity,
                    **common,
                )
            )
            posted += 1
        elif extra.startswith("policy_"):
            # Policy enforcement events. Three variants:
            #   policy_warn      -- threshold crossed; call proceeded.
            #   policy_degrade   -- threshold crossed; model swapped.
            #   policy_block     -- threshold crossed; call refused.
            # Source is hardcoded "server" because that's where the
            # closed-vocabulary fixtures need to land for the T17 spec
            # (local sensor thresholds only ever fire warnings).
            policy_event_type = extra
            base_payload: dict[str, Any] = {
                "source": "server",
                "threshold_pct": 80
                if policy_event_type == "policy_warn"
                else 90
                if policy_event_type == "policy_degrade"
                else 100,
                "tokens_used": 8000
                if policy_event_type == "policy_warn"
                else 9100
                if policy_event_type == "policy_degrade"
                else 10100,
                "token_limit": 10000,
            }
            if policy_event_type == "policy_degrade":
                base_payload["from_model"] = "claude-sonnet-4-6"
                base_payload["to_model"] = "claude-haiku-4-5"
            elif policy_event_type == "policy_block":
                base_payload["intended_model"] = "claude-opus-4-7"
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    policy_event_type,
                    timestamp=ts,
                    **base_payload,
                    **identity,
                    **common,
                )
            )
            posted += 1
        elif extra.startswith("mcp_"):
            # MCP event extras. Six event types, lean wire
            # shape (no LLM-baseline fields). The seeded ``server_name``
            # / ``transport`` use the first entry on the role's
            # ``mcp_servers`` list so per-event attribution lines up
            # with the session-level fingerprint the drawer shows.
            # capture_prompts ON for ``mcp_tool_call`` (arguments +
            # result), ``mcp_resource_read`` (content + mime), and
            # ``mcp_prompt_get`` (arguments + rendered) so T25's
            # capture-on assertions have something to read; the list
            # variants don't have capture-gated content.
            servers = role_cfg.get("mcp_servers") or []
            if not servers:
                # The mcp-active role declares ``mcp_servers``; without
                # it we can't seed coherent per-event attribution.
                # Skip with a warn rather than panic.
                print(
                    f"  warn: extras tag {extra!r} requires role.mcp_servers; "
                    f"skipping for {session_id[:8]}",
                    file=sys.stderr,
                )
                continue
            srv = servers[0]
            srv_name = srv["name"]
            srv_transport = srv["transport"]
            mcp_common: dict[str, Any] = {
                "server_name": srv_name,
                "transport": srv_transport,
                "duration_ms": 18 + 4 * i,
            }
            if extra == "mcp_tool_list":
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "mcp_tool_list",
                        timestamp=ts,
                        count=3,
                        **mcp_common,
                        **identity,
                        **common,
                    )
                )
                posted += 1
            elif extra == "mcp_tool_call":
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "mcp_tool_call",
                        timestamp=ts,
                        tool_name="echo",
                        arguments={"text": "phase5-fixture"},
                        result={
                            "content": [
                                {"type": "text", "text": "phase5-fixture"},
                            ],
                            "isError": False,
                        },
                        **mcp_common,
                        **identity,
                        **common,
                    )
                )
                posted += 1
            elif extra == "mcp_tool_call_failed":
                # Failed MCP tool call. Anchors the
                # MCPErrorIndicator E2E assertion (T25-16). The wire
                # ``error`` shape mirrors
                # sensor/flightdeck_sensor/interceptor/mcp.py::
                # _classify_mcp_error so the dashboard sees the same
                # structure a real sensor would emit.
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "mcp_tool_call",
                        timestamp=ts,
                        tool_name="search_database",
                        arguments={"query": "users where status='banned'"},
                        error={
                            "error_type": "invalid_params",
                            "error_class": "McpError",
                            "message": (
                                "Invalid SQL: 'banned' is not a recognized status"
                            ),
                            "code": -32602,
                        },
                        **mcp_common,
                        **identity,
                        **common,
                    )
                )
                posted += 1
            elif extra == "mcp_resource_list":
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "mcp_resource_list",
                        timestamp=ts,
                        count=1,
                        **mcp_common,
                        **identity,
                        **common,
                    )
                )
                posted += 1
            elif extra == "mcp_resource_read":
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "mcp_resource_read",
                        timestamp=ts,
                        resource_uri="mem://demo",
                        content_bytes=46,
                        mime_type="text/plain",
                        content={
                            "contents": [
                                {
                                    "uri": "mem://demo",
                                    "mimeType": "text/plain",
                                    "text": (
                                        "hello from the flightdeck reference MCP server"
                                    ),
                                },
                            ],
                        },
                        **mcp_common,
                        **identity,
                        **common,
                    )
                )
                posted += 1
            elif extra == "mcp_prompt_list":
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "mcp_prompt_list",
                        timestamp=ts,
                        count=1,
                        **mcp_common,
                        **identity,
                        **common,
                    )
                )
                posted += 1
            elif extra == "mcp_prompt_get":
                post_event(
                    make_event(
                        session_id,
                        agent_cfg["flavor"],
                        "mcp_prompt_get",
                        timestamp=ts,
                        prompt_name="greet",
                        arguments={"name": "phase5"},
                        rendered=[
                            {
                                "role": "user",
                                "content": {
                                    "type": "text",
                                    "text": "Please greet phase5.",
                                },
                            },
                            {
                                "role": "assistant",
                                "content": {
                                    "type": "text",
                                    "text": "Hello, phase5!",
                                },
                            },
                        ],
                        **mcp_common,
                        **identity,
                        **common,
                    )
                )
                posted += 1
            else:
                print(
                    f"  warn: unknown mcp_* extras tag {extra!r} for {session_id[:8]}; ignored",
                    file=sys.stderr,
                )
        elif extra.startswith("llm_error_"):
            err_type = extra[len("llm_error_") :]
            # Per-taxonomy http_status / retry_after defaults so the
            # seeded payloads look realistic. Anything not enumerated
            # here falls through to a generic 500 — keeps the seeder
            # tolerant of future taxonomy additions without forcing
            # a config update.
            err_meta = {
                "rate_limit": (429, "anthropic", "rate_limit_exceeded", 30, True),
                "context_overflow": (
                    400,
                    "anthropic",
                    "context_length_exceeded",
                    None,
                    False,
                ),
                "authentication": (401, "openai", "invalid_api_key", None, False),
                "timeout": (None, "openai", None, None, True),
            }.get(err_type, (500, "anthropic", None, None, False))
            http_status, provider, code, retry_after, retryable = err_meta
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "llm_error",
                    timestamp=ts,
                    error={
                        "error_type": err_type,
                        "provider": provider,
                        "http_status": http_status,
                        "provider_error_code": code,
                        "error_message": f"E2E seeded {err_type} error",
                        "request_id": f"req_e2e_{err_type}",
                        "retry_after": retry_after,
                        "is_retryable": retryable,
                    },
                    # Operator-actionable retry-chain context. terminal
                    # mirrors !is_retryable so non-retryable taxonomy
                    # entries (authentication, context_overflow) drive
                    # the TERMINAL facet without needing a separate
                    # extras tag.
                    retry_attempt=1,
                    terminal=not retryable,
                    **identity,
                    **common,
                )
            )
            posted += 1
        elif extra == "call_fields_post_call":
            # A metered Anthropic call through litellm carrying every
            # per-call token, serving and cost field, so the event
            # detail views have one call that renders each row. Values
            # satisfy the ingestion checks: reasoning <= output, the 1h
            # writes <= all cache writes, cost and source set together.
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "post_call",
                    timestamp=ts,
                    tokens_input=2400,
                    tokens_output=900,
                    tokens_total=3300,
                    tokens_used_session=320 + 3300,
                    tokens_cache_read=1800,
                    tokens_cache_creation=600,
                    tokens_cache_creation_1h=400,
                    tokens_reasoning=300,
                    latency_ms=5200,
                    provider="anthropic",
                    billing_mode="metered",
                    model_requested="anthropic/claude-sonnet-4-5",
                    model_served="claude-sonnet-4-5-20250929",
                    stop_reason="end_turn",
                    service_tier="standard",
                    speed="fast",
                    effort="xhigh",
                    inference_geo="us",
                    server_tool_use={"web_search_requests": 2},
                    cost_reported=0.0412,
                    cost_source="agent",
                    provider_metadata={
                        "platform": "anthropic",
                        "request_id": "req_e2e_call_fields",
                    },
                    **identity,
                    **{**common, "model": "claude-sonnet-4-5"},
                )
            )
            posted += 1
        elif extra == "prompt_content_post_call":
            # A captured Anthropic call shaped like a Claude Code turn:
            # a system prompt, a user message whose text is JSON, an
            # assistant message with text and tool_use blocks, and a
            # tool_result whose content is a JSON string. T123 reads the
            # Prompts panel's per-box Pretty / Raw views from it; the
            # stop_reason "tool_use" is how the spec finds it.
            # One long line in the Raw view: T123 checks it is wider
            # than the box unwrapped and fits wrapped.
            tool_result = json.dumps(
                {
                    "stdout": "README.md\nsensor\ndashboard\nplayground\ningestion"
                    "\nworkers\napi\ndocker\nplugin\nCHANGELOG.md",
                    "exitCode": 0,
                }
            )
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "post_call",
                    timestamp=ts,
                    tokens_input=1200,
                    tokens_output=80,
                    tokens_total=1280,
                    tokens_used_session=320 + 1280,
                    latency_ms=1900,
                    provider="anthropic",
                    stop_reason="tool_use",
                    has_content=True,
                    content={
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-5",
                        "system": "You are a coding agent. Answer in JSON when asked.",
                        "messages": [
                            {"role": "user", "content": '{"task":"list the repo","depth":1}'},
                            {
                                "role": "assistant",
                                "content": [
                                    {"type": "text", "text": "Listing the repository."},
                                    {
                                        "type": "tool_use",
                                        "id": "toolu_e2e_1",
                                        "name": "Bash",
                                        "input": {"command": "ls", "description": "List files"},
                                    },
                                ],
                            },
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "toolu_e2e_1",
                                        "content": tool_result,
                                    }
                                ],
                            },
                        ],
                        "tools": [
                            {
                                "name": "Bash",
                                "description": "Run a shell command",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"command": {"type": "string"}},
                                },
                            }
                        ],
                        "response": {
                            "id": "msg_e2e_prompt_content",
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "Two entries: README.md and sensor."}
                            ],
                            "stop_reason": "end_turn",
                        },
                        "session_id": session_id,
                        "event_id": "",
                        "captured_at": "2026-04-25T00:00:00Z",
                    },
                    **identity,
                    **{**common, "model": "claude-sonnet-4-5"},
                )
            )
            posted += 1
        else:
            print(
                f"  warn: unknown phase4_extras entry {extra!r} for {session_id[:8]}; ignored",
                file=sys.stderr,
            )

    return posted


def _session_is_complete(
    session_id: str,
    role_cfg: dict[str, Any] | None = None,
) -> bool:
    """Return True if the session already has every event the canonical
    timeline expects: the base sequence (>= MIN_EVENTS_FOR_COMPLETE)
    plus one event per ``phase4_extras`` entry, identified by the
    expected event_type signature.

    Without the phase4_extras check, an old seeded session that
    predates the canonical fixture's extras list would skip the
    re-emit forever — leaving fresh-active sessions without the
    embeddings + streaming events T14/T15 depend on. The extras check
    keeps the per-session idempotency tight: if any expected
    event_type is missing, treat the session as incomplete and
    re-seed (additive — duplicates are accepted because the seed
    runs in dev only, tests use .first() selectors). A run-glyph lane
    role (``lane_segments``) is complete when it holds one
    session_start per segment (``_lane_events_complete``).
    """
    if role_cfg is not None and "lane_segments" in role_cfg:
        return _lane_events_complete(session_id, _lane_spec(session_id, role_cfg))
    try:
        detail = get_session(session_id)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    events = detail.get("events") or []
    if len(events) < MIN_EVENTS_FOR_COMPLETE:
        return False
    # The session must carry its authoritative session_start event;
    # without it, the worker's lazy-create path stamps a NULL context
    # and the ``context.mcp_servers`` fingerprint never lands.
    # Counting events alone misses this case when an old dev DB
    # retains keep-alive extras (mcp_tool_list / mcp_tool_call / ...)
    # but the original session_start was wiped between runs.
    if not any(e.get("event_type") == "session_start" for e in events):
        return False
    extras: list[str] = list((role_cfg or {}).get("phase4_extras") or [])
    if not extras:
        return True
    # Map each extras tag to the event_type its seed emit would
    # produce. Multiple tags can map to the same event_type
    # (streaming_post_call + streaming_post_call_aborted both emit
    # post_call rows) — counted as separate occurrences so we don't
    # treat a single post_call as covering both.
    expected_counts: dict[str, int] = {}
    for tag in extras:
        if tag in (
            "embeddings",
            "embeddings_with_content_string",
            "embeddings_with_content_list",
        ):
            # All three variants emit event_type=embeddings; the
            # has_content + payload.input shape varies but the
            # event_type identifier is shared. Counting them as
            # one bucket is correct -- a session that has all
            # three needs three embeddings events.
            expected_counts["embeddings"] = expected_counts.get("embeddings", 0) + 1
        elif tag.startswith("llm_error_"):
            expected_counts["llm_error"] = expected_counts.get("llm_error", 0) + 1
        elif tag in (
            "mcp_tool_list",
            "mcp_tool_call",
            "mcp_resource_list",
            "mcp_resource_read",
            "mcp_prompt_list",
            "mcp_prompt_get",
        ):
            # Each MCP extras tag maps directly to its own
            # event_type row. Counted independently so a session
            # declaring all six needs six events of distinct types
            # to be considered complete.
            expected_counts[tag] = expected_counts.get(tag, 0) + 1
        elif tag == "mcp_tool_call_failed":
            # Failed mcp_tool_call. Same event_type
            # as the success variant but disambiguated by payload.error
            # in the actual_counts loop below. Counted under a private
            # synthetic key so the success and failure variants can
            # coexist on the same session without one masking the other.
            expected_counts["__mcp_tool_call_failed__"] = (
                expected_counts.get("__mcp_tool_call_failed__", 0) + 1
            )
        elif tag == "mcp_policy_user_remembered":
            expected_counts[tag] = expected_counts.get(tag, 0) + 1
        elif tag in ("signal_context_compacted", "signal_model_switched") or tag in SIGNALS_WITHOUT_TEXT:
            expected_counts["session_signal"] = (
                expected_counts.get("session_signal", 0) + 1
            )
        elif tag == "history_padding":
            expected_counts["tool_call"] = (
                expected_counts.get("tool_call", 0) + HISTORY_PADDING_EVENTS
            )
        elif tag in ("policy_warn", "policy_degrade", "policy_block"):
            # Each policy_* tag maps directly to its own event_type
            # row. Counted independently so a session declaring all
            # three needs three events of distinct types to be
            # complete.
            expected_counts[tag] = expected_counts.get(tag, 0) + 1
        elif tag in ("streaming_post_call", "streaming_post_call_aborted"):
            # Disambiguate streaming post_call from the base post_call
            # by requiring the streaming sub-object on the payload.
            expected_counts["__streaming_post_call__"] = (
                expected_counts.get("__streaming_post_call__", 0) + 1
            )
        elif tag == "call_fields_post_call":
            # Identified by its stop_reason, end_turn, which no base
            # post_call carries.
            expected_counts["__call_fields_post_call__"] = (
                expected_counts.get("__call_fields_post_call__", 0) + 1
            )
        elif tag == "prompt_content_post_call":
            # Identified by its stop_reason, tool_use.
            expected_counts["__prompt_content_post_call__"] = (
                expected_counts.get("__prompt_content_post_call__", 0) + 1
            )
    actual_counts: dict[str, int] = {}
    for e in events:
        et = e.get("event_type", "")
        payload = e.get("payload") or {}
        # mcp_tool_call_failed gets counted BEFORE the generic mcp_tool_call
        # bump so a single failure row doesn't double-credit success +
        # failure under one event.
        if et == "mcp_tool_call" and payload.get("error"):
            key = "__mcp_tool_call_failed__"
            actual_counts[key] = actual_counts.get(key, 0) + 1
            continue
        if et in expected_counts:
            actual_counts[et] = actual_counts.get(et, 0) + 1
        if et == "post_call" and payload.get("streaming"):
            key = "__streaming_post_call__"
            actual_counts[key] = actual_counts.get(key, 0) + 1
        if et == "post_call" and payload.get("stop_reason") == "end_turn":
            key = "__call_fields_post_call__"
            actual_counts[key] = actual_counts.get(key, 0) + 1
        if et == "post_call" and payload.get("stop_reason") == "tool_use":
            key = "__prompt_content_post_call__"
            actual_counts[key] = actual_counts.get(key, 0) + 1
    for key, want in expected_counts.items():
        if actual_counts.get(key, 0) < want:
            return False
    return True


_VALID_FORCE_STATES = frozenset({"active", "idle", "stale", "lost", "closed"})


def _backdate_session(
    session_id: str,
    started_offset_sec: int,
    ended_offset_sec: int | None,
    force_state: str | None = None,
    last_seen_offset_sec: int | None = None,
) -> None:
    """Force started_at / last_seen_at / ended_at to the declared offsets
    via ``docker exec psql``. The worker stamps NOW() for these columns
    on every event write, so the only way to land an "aged" or "stale"
    fixture deterministically is to UPDATE directly after the events
    land.

    Mirrors test_session_states.py:269's pattern. Best-effort — if
    psql isn't reachable or the row isn't there yet, the function logs
    and continues; the test that relies on the backdate will surface
    the gap clearly.

    ``force_state`` overrides the state column explicitly — used for
    aged-closed so a session_end event that raced or missed the FK
    window does not leave the fixture in state='active'. For stale we
    leave the state alone and let the reconciler classify naturally
    based on last_seen_at.

    ``last_seen_offset_sec`` backdates an open run's last_seen_at
    apart from its started_at (a lost run that ran for a while before
    its last signal); without it last_seen_at equals started_at. A
    closed run's last_seen_at always equals its ended_at, as a real
    session_end stamps both.

    Hardening: although every input here comes
    from hardcoded Python literals in canonical.json or int-coerced
    offsets (so the code is unreachable as a SQLi vector in practice),
    we explicitly:
      1. Validate force_state against the closed vocabulary.
      2. Use abs(int(...)) on offsets so a non-int leak from a future
         caller cannot land arbitrary characters.
      3. Validate session_id as UUID format before interpolation.
    The seeder remains f-string driven because ``docker exec psql``
    takes a single -c argument string; switching to psycopg parameter
    binding would require linking psycopg into the seeder which is
    out of scope for a dev fixture.
    """
    if force_state is not None and force_state not in _VALID_FORCE_STATES:
        raise ValueError(
            f"force_state={force_state!r} is not in the closed vocabulary "
            f"{sorted(_VALID_FORCE_STATES)}",
        )
    # Defensive UUID-shape check on the session_id we interpolate.
    try:
        UUID(session_id)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"_backdate_session: session_id {session_id!r} is not a UUID"
        ) from exc
    started_secs = abs(int(started_offset_sec))
    started_expr = f"NOW() - INTERVAL '{started_secs} seconds'"
    parts = [
        f"started_at = {started_expr}",
    ]
    if ended_offset_sec is None:
        if last_seen_offset_sec is None:
            parts.append(f"last_seen_at = {started_expr}")
        else:
            last_seen_secs = abs(int(last_seen_offset_sec))
            parts.append(f"last_seen_at = NOW() - INTERVAL '{last_seen_secs} seconds'")
    else:
        ended_secs = abs(int(ended_offset_sec))
        parts.append(f"last_seen_at = NOW() - INTERVAL '{ended_secs} seconds'")
        parts.append(f"ended_at = NOW() - INTERVAL '{ended_secs} seconds'")
    if force_state is not None:
        # force_state passed the whitelist above so direct interpolation
        # is safe at this point. (Belt-and-braces.)
        parts.append(f"state = '{force_state}'")
    set_clause = ", ".join(parts)
    sql = f"UPDATE sessions SET {set_clause} WHERE session_id = '{session_id}'::uuid"
    try:
        result = subprocess.run(
            [
                "docker",
                "exec",
                POSTGRES_CONTAINER,
                "psql",
                "-U",
                "flightdeck",
                "-d",
                POSTGRES_DB,
                "-c",
                sql,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            print(
                f"  warn: psql backdate for {session_id} returned "
                f"{result.returncode}: {result.stderr.strip()}",
                file=sys.stderr,
            )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(
            f"  warn: psql backdate for {session_id} failed: {exc}",
            file=sys.stderr,
        )


def _wait_for_fleet_visibility(expected_agent_names: list[str], timeout: float) -> None:
    """Poll GET /v1/fleet until every expected agent_name is present.

    The fleet endpoint is what Playwright tests land on, so this is the
    correct success signal — not the per-session detail endpoint.
    """
    import urllib.request

    # ``per_page=200`` is the server's hard cap (see api/internal/
    # handlers/fleet.go). The seeder polls one page; under realistic
    # dev DB pollution (this repo's local dev sees 130+ accumulated
    # ``e2e-*`` agents from prior test runs) the canonical fixtures
    # can fall off page 1 with the default 50, hanging the seeder
    # waiting for an agent that's actually present but on page 2+.
    # 200 fits any realistic dev fleet; if the dev DB ever exceeds
    # 200 agents the seed should iterate pages, but that's a future
    # concern.
    deadline = time.time() + timeout
    missing: list[str] = list(expected_agent_names)
    while time.time() < deadline:
        req = urllib.request.Request(
            f"{API_URL}/v1/fleet?per_page=200",
            headers=auth_headers(),
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read())
        live_names = {a.get("agent_name", "") for a in (payload.get("agents") or [])}
        missing = [n for n in expected_agent_names if n not in live_names]
        if not missing:
            return
        time.sleep(1.0)
    raise TimeoutError(
        f"Fleet did not surface all E2E fixtures after {timeout}s. "
        f"Missing: {missing}. Check workers logs."
    )


def _refresh_fanout(
    agents_cfg: list[dict[str, Any]],
    roles_cfg: dict[str, dict[str, Any]],
) -> int:
    """Pin the fan-out fixture's open runs and post one event on each.

    The roles that declare ``fanout_group`` (one ``coordinator``, its
    ``worker`` runs) are pinned ``active`` in ONE psql call: psql runs
    a multi-statement ``-c`` string as a single transaction, so every
    row shares one NOW() and the workers start at exactly the same
    instant, as a coordinator's same-role fan-out does. started_at
    comes from each role's ``started_offset_sec``; last_seen_at is
    NOW(), so the reconciler never ages them during a run, and
    ended_at is cleared because only an open run belongs here.

    Then the coordinator posts its spawn tool_call
    ``FANOUT_SPAWN_LEAD_SEC`` before the workers start, and each worker
    posts one tool_call at its start, so the window holds a fresh
    connector pair for every worker whichever range a spec picks.

    Runs on the full seed and on every keep-alive cycle. Returns the
    number of sessions refreshed (0 when the fixture is absent).
    """
    coordinator: tuple[dict[str, Any], str, str] | None = None
    workers: list[tuple[dict[str, Any], str, str]] = []
    for agent_cfg in agents_cfg:
        for role in agent_cfg["session_roles"]:
            group = roles_cfg[role].get("fanout_group")
            if group is None:
                continue
            entry = (agent_cfg, role, _derive_session_id(agent_cfg["agent_name"], role))
            if group == "coordinator":
                coordinator = entry
            elif group == "worker":
                workers.append(entry)
            else:
                raise ValueError(f"role {role!r}: unknown fanout_group {group!r}")
    if coordinator is None or not workers:
        return 0

    pinned = [coordinator, *workers]
    statements = []
    for _agent_cfg, role, session_id in pinned:
        # ``session_id`` is a uuid5 from _derive_session_id and the
        # offset an int-coerced canonical constant, so neither can
        # carry SQL syntax into the interpolated statement.
        UUID(session_id)
        started_secs = abs(int(roles_cfg[role]["started_offset_sec"]))
        statements.append(
            "UPDATE sessions SET state='active', ended_at=NULL, "
            f"last_seen_at=NOW(), started_at=NOW() - INTERVAL '{started_secs} seconds' "
            f"WHERE session_id='{session_id}'::uuid"
        )
    id_list = ", ".join(f"'{session_id}'::uuid" for _a, _r, session_id in pinned)
    # Only an open run belongs here, so a session_end on one of these
    # runs came from outside the seeder (the reaper, or a client closing
    # a fixture run mid-suite) and would draw a second segment.
    statements.append(
        f"DELETE FROM events WHERE session_id IN ({id_list}) AND event_type = 'session_end'"
    )
    statements.append(
        "UPDATE agents SET last_seen_at=NOW() WHERE agent_id IN "
        f"(SELECT agent_id FROM sessions WHERE session_id IN ({id_list}))"
    )
    try:
        result = subprocess.run(
            [
                "docker",
                "exec",
                POSTGRES_CONTAINER,
                "psql",
                "-U",
                "flightdeck",
                "-d",
                POSTGRES_DB,
                "-c",
                "; ".join(statements),
            ],
            capture_output=True,
            text=True,
            timeout=PSQL_EXEC_TIMEOUT_SEC,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(f"  warn: fan-out pin failed: {exc}", file=sys.stderr)
        return 0
    if result.returncode != 0:
        print(
            f"  warn: fan-out pin returned {result.returncode}: {result.stderr.strip()}",
            file=sys.stderr,
        )
        return 0

    def _post_tool_call(
        agent_cfg: dict[str, Any],
        role: str,
        session_id: str,
        offset_sec: int,
        tool_name: str,
    ) -> None:
        kwargs: dict[str, Any] = {
            "agent_type": agent_cfg["agent_type"],
            "client_type": agent_cfg["client_type"],
            "user": agent_cfg["user"],
            "hostname": agent_cfg["hostname"],
            "agent_name": agent_cfg["agent_name"],
            "framework": agent_cfg["framework"],
            "model": agent_cfg["model"],
            "host": agent_cfg["host"],
        }
        # A worker's events carry its agent_role so the worker's
        # UpsertSession keeps the row a sub-agent run.
        agent_role = roles_cfg[role].get("agent_role")
        if agent_role:
            kwargs["agent_role"] = agent_role
        post_event(
            make_event(
                session_id,
                agent_cfg["flavor"],
                "tool_call",
                timestamp=_shift_timestamp(offset_sec),
                tool_name=tool_name,
                tool_input={"reason": "seed keeps the fan-out fixture in window"},
                tool_result={"ok": True},
                **kwargs,
            )
        )

    workers_started = int(roles_cfg[workers[0][1]]["started_offset_sec"])
    coord_cfg, coord_role, coord_sid = coordinator
    _post_tool_call(
        coord_cfg,
        coord_role,
        coord_sid,
        workers_started - FANOUT_SPAWN_LEAD_SEC,
        "Agent",
    )
    for agent_cfg, role, session_id in workers:
        _post_tool_call(
            agent_cfg,
            role,
            session_id,
            int(roles_cfg[role]["started_offset_sec"]),
            "e2e_fanout_work",
        )
    return len(pinned)


# Run-glyph lane fixtures (roles that declare ``lane_segments``). Each
# role is one run made of the declared segments, ``[start, end]`` offsets
# in seconds from NOW (``end`` null for a segment still open), in the
# state ``lane_state``. The lane pin moves the run's session row back to
# those offsets on the full seed and on every keep-alive cycle, with its
# whole event stream when the role sets ``lane_shift_events`` (a run
# whose spec reads its session_end boundaries), every lane run in one
# psql call so they share one NOW(). The worst drift a spec sees is one keep-alive cycle (a seed pass
# plus 30 s) plus the spec's own runtime; every offset leaves that much
# room inside the time range its spec reads it at.
_LANE_STATES = frozenset({"active", "stale", "closed", "lost"})

# How long ago the lane agents were last seen, as the pin sets it. Past
# the Fleet's 15 s LIVE bucket and well inside its 5 min RECENT bucket
# (dashboard/src/lib/fleet-ordering.ts), and re-pinned every keep-alive
# cycle: the lane rows sit just below the LIVE rows, where the lane specs
# reach them in a few scroll steps, without pushing the LIVE rows other
# specs read (T103's child rows at a 900 px viewport) out of view.
LANE_AGENT_SEEN_AGO_SEC = 60


def _lane_spec(label: str, role_cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate a lane role's config and return its parts. ``label`` names
    the role (or its session) in an error.

    Returns ``segments`` (a list of ``(start, end | None)`` float
    offsets), ``state``, ``last_seen`` (the offset of the run's last
    signal, None for an open run whose last signal is NOW) and
    ``close_reason`` (the last session_end's, for a closed run) and
    ``shift_events`` (whether the pin moves the run's events with its
    row).
    """
    state = role_cfg["lane_state"]
    if state not in _LANE_STATES:
        raise ValueError(
            f"{label}: lane_state {state!r} is not one of {sorted(_LANE_STATES)}"
        )
    segments = [
        (float(start), None if end is None else float(end))
        for start, end in role_cfg["lane_segments"]
    ]
    if not segments:
        raise ValueError(f"{label}: lane_segments is empty")
    for i, (start, end) in enumerate(segments):
        last = i == len(segments) - 1
        if end is None and not (last and state != "closed"):
            raise ValueError(
                f"{label}: only the last segment of an open or lost run is open"
            )
        if end is not None and end < start:
            raise ValueError(f"{label}: segment {i} ends before it starts")
    last_seen = role_cfg.get("lane_last_seen_offset_sec")
    if state in ("lost", "stale") and last_seen is None:
        raise ValueError(f"{label}: a {state} run needs lane_last_seen_offset_sec")
    if state == "closed" and last_seen is None:
        last_seen = segments[-1][1]
    return {
        "segments": segments,
        "state": state,
        "last_seen": None if last_seen is None else float(last_seen),
        "close_reason": role_cfg.get("lane_close_reason", "normal_exit"),
        "shift_events": bool(role_cfg.get("lane_shift_events")),
    }


def _lane_events_complete(session_id: str, spec: dict[str, Any]) -> bool:
    """True when the run already holds one session_start per segment."""
    try:
        detail = get_session(session_id)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    starts = sum(
        1 for e in detail.get("events") or [] if e.get("event_type") == "session_start"
    )
    return starts >= len(spec["segments"])


def _post_lane_events(
    *,
    agent_cfg: dict[str, Any],
    session_id: str,
    spec: dict[str, Any],
) -> int:
    """Post a lane run's events: per segment a session_start, one
    tool_call (at the run's last signal for the last segment of a lost
    or reaped run, else inside the segment) and, for a segment that
    ended, its session_end. Returns the number of events posted."""
    identity = {
        "agent_type": agent_cfg["agent_type"],
        "client_type": agent_cfg["client_type"],
        "user": agent_cfg["user"],
        "hostname": agent_cfg["hostname"],
        "agent_name": agent_cfg["agent_name"],
        "host": agent_cfg["host"],
        "framework": agent_cfg["framework"],
        "model": agent_cfg["model"],
    }
    segments = spec["segments"]
    posted = 0
    for i, (start, end) in enumerate(segments):
        last = i == len(segments) - 1
        post_event(
            make_event(
                session_id,
                agent_cfg["flavor"],
                "session_start",
                timestamp=_shift_timestamp_ms(start),
                **identity,
            )
        )
        posted += 1
        if i == 0 and wait_for_session_in_fleet(session_id, timeout=5.0) is None:
            print(
                f"  warn: {session_id[:8]} session_start did not surface in 5s; "
                "subsequent event inserts may FK-violate",
                file=sys.stderr,
            )
        if last and spec["last_seen"] is not None and spec["last_seen"] >= start:
            signal = spec["last_seen"]
        elif end is None:
            signal = start + 1
        else:
            signal = (start + end) / 2
        post_event(
            make_event(
                session_id,
                agent_cfg["flavor"],
                "tool_call",
                timestamp=_shift_timestamp_ms(signal),
                tool_name="e2e_lane_work",
                tool_input={"segment": i},
                tool_result={"ok": True},
                **identity,
            )
        )
        posted += 1
        # A run whose events stay where they were posted reads its
        # boundaries from its pinned row: a session_end would go stale
        # as the pin moves the row, so only the declared reaper close,
        # which marks the run reaped rather than dating its end, is
        # posted for it.
        reaper_close = last and spec["close_reason"] == "orphan_timeout"
        if end is not None and (spec["shift_events"] or reaper_close):
            post_event(
                make_event(
                    session_id,
                    agent_cfg["flavor"],
                    "session_end",
                    timestamp=_shift_timestamp_ms(end),
                    close_reason=spec["close_reason"] if last else "normal_exit",
                    **identity,
                )
            )
            posted += 1
    return posted


def _interval(offset_sec: float) -> str:
    """``NOW() + offset`` as SQL, for an offset from canonical.json.
    The float() guard keeps anything but a number out of the text."""
    return f"NOW() + INTERVAL '{float(offset_sec):.3f} seconds'"


def _pin_lane_fixtures(
    agents_cfg: list[dict[str, Any]],
    roles_cfg: dict[str, dict[str, Any]],
) -> int:
    """Move every lane run's session row back to its declared offsets
    from NOW (see the lane comment above), and with it the events of a
    role that sets ``lane_shift_events``. Runs on the full seed and on
    every keep-alive cycle; returns the number of runs pinned.

    A run whose events stay put reads its boundaries from its pinned
    row: the swimlane ignores events dated before ``started_at``. Its
    one boundary event that still counts is a declared reaper close,
    read for its ``close_reason`` rather than its time.

    All lane runs are pinned in one psql call, one transaction, so they
    share one NOW() and the pin costs the seed one ``docker exec``. The
    agents' ``last_seen_at`` is pinned ``LANE_AGENT_SEEN_AGO_SEC`` back
    (see there), so their rows sit just below the Fleet's LIVE rows.

    A stack left running without the keep-alive lets the worker's
    reconciler and orphan-timeout reaper act on these runs; the pin puts
    the rows back and drops every ``session_end`` the role does not
    declare, which would otherwise end a segment the spec reads as open
    (or, shifted, land in the future)."""
    statements: list[str] = []
    lane_ids: list[str] = []
    pinned = 0
    for agent_cfg in agents_cfg:
        for role in agent_cfg["session_roles"]:
            role_cfg = roles_cfg[role]
            if "lane_segments" not in role_cfg:
                continue
            spec = _lane_spec(role, role_cfg)
            session_id = _derive_session_id(agent_cfg["agent_name"], role)
            # A uuid5 from _derive_session_id; the guard keeps the
            # interpolated literal a UUID.
            UUID(session_id)
            first_start = spec["segments"][0][0]
            last_end = spec["segments"][-1][1]
            # A session_end the role does not declare came from outside
            # the seeder: the reaper's close of a run left silent, or a
            # client closing a fixture run mid-suite. Keep only the
            # seeder's own: a closed segment's, which always names a
            # close_reason, and the declared reaper close.
            keep = (
                "payload->>'close_reason' = 'orphan_timeout'"
                if spec["close_reason"] == "orphan_timeout"
                else "FALSE"
            )
            if spec["shift_events"]:
                keep = (
                    f"({keep} OR (payload->>'close_reason' IS NOT NULL "
                    "AND payload->>'close_reason' <> 'orphan_timeout'))"
                )
            statements.append(
                "DELETE FROM events "
                f"WHERE session_id = '{session_id}'::uuid "
                f"AND event_type = 'session_end' AND NOT {keep}"
            )
            if spec["shift_events"]:
                # Shift the run's whole event stream so its first event
                # sits at the first segment's start: the events keep
                # their spacing, so every boundary lands on its declared
                # offset.
                statements.append(
                    "UPDATE events e SET occurred_at = e.occurred_at + "
                    f"(({_interval(first_start)}) - first.at) "
                    "FROM (SELECT MIN(occurred_at) AS at FROM events "
                    f"WHERE session_id = '{session_id}'::uuid) first "
                    f"WHERE e.session_id = '{session_id}'::uuid AND first.at IS NOT NULL"
                )
            if spec["state"] == "active":
                row = "state='active', ended_at=NULL, last_seen_at=NOW()"
            elif spec["state"] in ("lost", "stale"):
                # A stale run is open and quiet since its last signal; the
                # reconciler leaves it stale until the lost threshold, and
                # the pin re-dates it every cycle long before that.
                row = (
                    f"state='{spec['state']}', ended_at=NULL, "
                    f"last_seen_at={_interval(spec['last_seen'])}"
                )
            else:
                row = (
                    f"state='closed', ended_at={_interval(last_end)}, "
                    f"last_seen_at={_interval(spec['last_seen'])}"
                )
            statements.append(
                f"UPDATE sessions SET {row}, started_at={_interval(first_start)} "
                f"WHERE session_id='{session_id}'::uuid"
            )
            pinned += 1
            lane_ids.append(session_id)
    if not statements:
        return 0
    id_list = ", ".join(f"'{sid}'::uuid" for sid in lane_ids)
    statements.append(
        "UPDATE agents SET last_seen_at = NOW() - "
        f"INTERVAL '{int(LANE_AGENT_SEEN_AGO_SEC)} seconds' WHERE agent_id IN "
        f"(SELECT agent_id FROM sessions WHERE session_id IN ({id_list}))"
    )
    try:
        # psql runs a multi-statement -c string as one transaction.
        result = subprocess.run(
            [
                "docker",
                "exec",
                POSTGRES_CONTAINER,
                "psql",
                "-U",
                "flightdeck",
                "-d",
                POSTGRES_DB,
                "-c",
                "; ".join(statements),
            ],
            capture_output=True,
            text=True,
            timeout=PSQL_EXEC_TIMEOUT_SEC,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(f"  warn: lane pin failed: {exc}", file=sys.stderr)
        return 0
    if result.returncode != 0:
        print(
            f"  warn: lane pin returned {result.returncode}: {result.stderr.strip()}",
            file=sys.stderr,
        )
        return 0
    return pinned


def seed(mode: str = "full") -> None:
    """Seed canonical E2E fixtures.

    ``mode="full"`` (default): seed sessions that aren't already complete,
    wait for fleet visibility, then run the active-role refresh + backdate
    pass. The Playwright globalSetup invokes this once at job start.

    ``mode="active-only"``: skip the initial-seed loop, the fleet-visibility
    wait, AND the closed/aged/stale backdating. Run ONLY the active-role
    refresh path (fresh-active / error-active / mcp-active / policy-active).
    Used by the Playwright globalSetup keep-alive watchdog so the workers'
    reconciler (``ReconcileStaleSessions`` in workers/internal/writer/
    postgres.go, ticking every FLIGHTDECK_RECONCILER_INTERVAL_SECS with a
    2-min stale threshold) cannot age the seeded "fresh"-class fixtures
    past ``state='active'``
    while the test suite runs. The sub-agent E2E specs (T28–T40)
    push the suite past 5 minutes — well beyond the original 2-min
    seed-to-test-completion window the no-keep-alive design assumed.
    """
    print(f"[seed] waiting for services at {INGESTION_URL} / {API_URL} ...")
    wait_for_services(timeout=30)

    with CANONICAL_PATH.open() as fh:
        cfg = json.load(fh)

    roles_cfg: dict[str, dict[str, Any]] = cfg["session_roles"]
    agents_cfg: list[dict[str, Any]] = cfg["agents"]

    total_sessions = sum(len(a["session_roles"]) for a in agents_cfg)
    print(
        f"[seed] canonical dataset: {len(agents_cfg)} agents, {total_sessions} sessions"
    )

    seeded: int = 0
    skipped: int = 0
    backdated: int = 0
    # Agents that received at least one new session this run. Only
    # these need the fleet-visibility wait: an agent whose every role
    # was skipped is already persisted, and its backdated roles
    # (ancient-only sits nine days in the past) are legitimately
    # outside the fleet window, so waiting for it on a re-seed can
    # never succeed.
    touched_agents: list[str] = []

    if mode == "full":
        for agent_cfg in agents_cfg:
            for role in agent_cfg["session_roles"]:
                role_cfg = roles_cfg[role]
                session_id = _derive_session_id(agent_cfg["agent_name"], role)

                if _session_is_complete(session_id, role_cfg):
                    print(
                        f"  skip {agent_cfg['agent_name']}/{role} ({session_id[:8]}) — already has events"
                    )
                    skipped += 1
                    continue

                posted = _post_session_events(
                    agent_cfg=agent_cfg,
                    session_id=session_id,
                    role_cfg=role_cfg,
                )
                seeded += 1
                if agent_cfg["agent_name"] not in touched_agents:
                    touched_agents.append(agent_cfg["agent_name"])
                print(
                    f"  seeded {agent_cfg['agent_name']}/{role} ({session_id[:8]}) — {posted} events"
                )

        if touched_agents:
            print(
                f"[seed] waiting for worker to persist {len(touched_agents)} agents ..."
            )
            _wait_for_fleet_visibility(touched_agents, timeout=SEED_READY_TIMEOUT_SEC)
        else:
            print(
                "[seed] every canonical session already present; no fleet wait needed"
            )

    # Backdate aged-closed / stale sessions so their visible timestamps
    # match the declared offsets. Done AFTER the fleet-visibility wait
    # so the worker has finished stamping NOW() on every column before
    # we move them. aged-closed also gets an explicit state='closed'
    # override because a session_end that races the session_start
    # insert leaves the row in state='active'; the UI renders state by
    # the enum, not by presence of ended_at.
    #
    # fresh-active is *forward-dated* on every seed run (not skipped by
    # idempotency) because wall-clock time between seed and
    # Playwright run drifts last_seen_at into the reconciler's 2-min
    # stale window. The session_id is stable (uuid5-derived) so
    # re-stamping last_seen_at = NOW() and pinning state='active'
    # keeps the fixture semantics consistent without re-emitting
    # events. Matches the aged-closed/stale pattern: the UI reads
    # state enum + last_seen_at, not the event stream's recency.
    for agent_cfg in agents_cfg:
        for role in agent_cfg["session_roles"]:
            role_cfg = roles_cfg[role]
            session_id = _derive_session_id(agent_cfg["agent_name"], role)
            if role in (
                "fresh-active",
                "error-active",
                "concurrent-run-a",
                "concurrent-run-b",
                "fresh-subagent-in-window",
                "connector-parent-fresh",
            ):
                # Pin state='active' and last_seen_at to NOW. Runs on
                # every seed invocation so the session stays fresh
                # relative to the Playwright run even if the previous
                # seed landed 10 min ago. ``error-active`` shares this
                # path so its 4 llm_error events + aborted stream
                # remain visible alongside an ``active`` state badge
                # — T15's aborted scene and T16's filter-then-click
                # path both rely on the role being state=active.
                #
                # ALSO emit a fresh tool_call event (timestamp=NOW-5s)
                # on every seed run. Without this, the event stream's
                # newest timestamp stays frozen at original-seed-time;
                # the Fleet swimlane defaults to a 1-minute domain,
                # so events older than 60s are filtered out at render
                # time (timeline/SwimLane.tsx AggregatedSessionEvents
                # line 655). The refresh keeps a visible circle in the
                # swimlane regardless of how much wall-clock time
                # passed between seeds.
                # ALSO bump the corresponding agents.last_seen_at so
                # the fleet endpoint's bucket sort places this agent
                # near the top of the swimlane. UpsertAgent fires on
                # session_start only; subsequent tool_call events
                # don't touch the agents row, so without this manual
                # pin the agent's last_seen_at stays frozen at
                # original seed time. Without the pin the agent ranks
                # in a "stale" bucket and the IntersectionObserver
                # virtualizes its row off-screen at default viewport
                # — connectors and event circles never materialize
                # because the LIVE row never mounts. Post-fix: the
                # agent sits at the top of the swimlane and its row
                # is always in the materialized band.
                #
                # ``ended_at=NULL`` keeps the row the open run it is
                # declared as. Something outside the suite can close a
                # fixture run (a Stop All, a session_end from another
                # process); pinning it active with that stale ended_at
                # left a row that read as ended before it started, so
                # the swimlane anchored both of T52's concurrent runs to
                # the top edge.
                sql = (
                    "UPDATE sessions SET "
                    "state='active', "
                    "ended_at=NULL, "
                    "last_seen_at=NOW(), "
                    "started_at=NOW() - INTERVAL '30 seconds' "
                    f"WHERE session_id='{session_id}'::uuid; "
                    "UPDATE agents SET last_seen_at=NOW() "
                    f"WHERE agent_id = (SELECT agent_id FROM sessions "
                    f"WHERE session_id='{session_id}'::uuid)"
                )
                try:
                    subprocess.run(
                        [
                            "docker",
                            "exec",
                            POSTGRES_CONTAINER,
                            "psql",
                            "-U",
                            "flightdeck",
                            "-d",
                            POSTGRES_DB,
                            "-c",
                            sql,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    # Emit a fresh tool_call so the session has an
                    # in-window event for the default 1m swimlane
                    # domain. Skipped in active-only (keep-alive)
                    # mode — the watchdog runs every 30 sec during
                    # the test suite and a steady stream of fresh
                    # events perturbs swimlane-scroll-position
                    # tests like T24 (the rendering rightmost-edge
                    # auto-follow recomputes on each new circle).
                    # The reconciler-defeating purpose of the
                    # watchdog is satisfied entirely by the SQL pin
                    # above; the swimlane-window concern only
                    # matters once at seed time, not every 30 sec.
                    identity = {
                        "agent_type": agent_cfg["agent_type"],
                        "client_type": agent_cfg["client_type"],
                        "user": agent_cfg["user"],
                        "hostname": agent_cfg["hostname"],
                        "agent_name": agent_cfg["agent_name"],
                    }
                    # Emit a fresh tool_call event in active-only
                    # mode ONLY for the two specific sessions
                    # that anchor the SubAgentConnector
                    # overlay: the ``fresh-subagent-in-window``
                    # child and its parent ``e2e-test-coding-
                    # agent/fresh-active`` root. Without an
                    # in-window event on BOTH endpoints, the
                    # connector geometry pass produces 0 specs
                    # and the overlay reports
                    # data-connector-count="0". Scoping the
                    # emission to just these two sessions keeps
                    # the other active-role fixtures'
                    # event streams stable across keep-alive
                    # cycles — T14 / T15 / T16 / T17 / T24 /
                    # T25 assertions on specific event counts
                    # and orderings stay reliable. Sub-agent
                    # roles emit ``agent_role`` via the
                    # make_event helper so the worker's
                    # UpsertSession preserves the sub-agent
                    # identity rather than collapsing it into
                    # a root row.
                    is_connector_anchor = role in (
                        "fresh-subagent-in-window",
                        "connector-parent-fresh",
                    )
                    if mode == "active-only" and not is_connector_anchor:
                        backdated += 1
                        continue
                    role_for_id = role_cfg.get("agent_role")
                    event_kwargs: dict[str, Any] = {
                        "framework": agent_cfg["framework"],
                        "model": agent_cfg["model"],
                        "host": agent_cfg["host"],
                        **identity,
                    }
                    if role_for_id:
                        event_kwargs["agent_role"] = role_for_id
                    post_event(
                        make_event(
                            session_id,
                            agent_cfg["flavor"],
                            "tool_call",
                            timestamp=_shift_timestamp(-5),
                            tool_name="e2e_refresh",
                            tool_input={
                                "reason": "seed keeps fresh-active in 1m swimlane window"
                            },
                            tool_result={"ok": True},
                            **event_kwargs,
                        )
                    )
                    backdated += 1
                except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
                    print(
                        f"  warn: fresh-active refresh for {session_id} failed: {exc}",
                        file=sys.stderr,
                    )
                continue
            if role == "fresh-closed-in-window":
                # Anchor fixture for the RunBracket end-square glyph.
                # Pin state='closed' with started_at AND ended_at
                # both inside the swimlane's default 1-minute domain
                # so the square (■) has a place to render — the
                # other ``recent-closed`` role started 10 min ago
                # and both endpoints fall outside the 1 min window.
                # Runs on every keep-alive cycle so the timestamps
                # don't drift past the window between Playwright
                # runs.
                #
                # Interpolation safety: ``session_id`` is the only
                # operand that could be injection-sensitive
                # (UUID-shaped value sourced from the canonical
                # fixture). It is bound by psql via ``-v sid=<uuid>``
                # and substituted as ``:'sid'::uuid`` inside the
                # SQL — psql parses the binding, not Python. The
                # two INTERVAL operands are integer constants
                # defined at module scope (not user input) and
                # are f-string-interpolated into the SQL text;
                # this is benign because they cannot carry SQL
                # syntax, but the comment is explicit about which
                # operands are bound vs interpolated so a future
                # contributor adding a user-supplied operand
                # doesn't assume the whole statement is
                # injection-free.
                sql = (
                    "UPDATE sessions SET "
                    "state='closed', "
                    f"started_at=NOW() - INTERVAL '{FRESH_CLOSED_STARTED_AGO_S} seconds', "
                    f"ended_at=NOW() - INTERVAL '{FRESH_CLOSED_ENDED_AGO_S} seconds', "
                    f"last_seen_at=NOW() - INTERVAL '{FRESH_CLOSED_ENDED_AGO_S} seconds' "
                    "WHERE session_id=:'sid'::uuid; "
                    # Also bump the agents.last_seen_at — same
                    # rationale as the fresh-active block above.
                    "UPDATE agents SET last_seen_at=NOW() "
                    "WHERE agent_id = (SELECT agent_id FROM sessions "
                    "WHERE session_id=:'sid'::uuid)"
                )
                try:
                    subprocess.run(
                        [
                            "docker",
                            "exec",
                            "-i",
                            POSTGRES_CONTAINER,
                            "psql",
                            "-U",
                            "flightdeck",
                            "-d",
                            POSTGRES_DB,
                            "-v",
                            f"sid={session_id}",
                        ],
                        input=sql,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    backdated += 1
                except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
                    print(
                        f"  warn: fresh-closed-in-window refresh for {session_id} failed: {exc}",
                        file=sys.stderr,
                    )
                continue
            if role == "mcp-active":
                # Re-emit the six
                # MCP_* events with timestamp=NOW each seed run so the
                # Fleet swimlane window (max 1h) always carries fresh
                # MCP traffic for the Supervisor's Chrome walkthrough
                # AND for T25-13's hexagon assertion. The session_start
                # path is gated by the standard idempotency check
                # (already-seeded sessions are skipped) which keeps
                # the context.mcp_servers fingerprint write-once.
                # Re-emitting the extras only — not the session_start —
                # avoids touching the worker's UpsertSession ON
                # CONFLICT path on every run.
                identity = {
                    "agent_type": agent_cfg["agent_type"],
                    "client_type": agent_cfg["client_type"],
                    "user": agent_cfg["user"],
                    "hostname": agent_cfg["hostname"],
                    "agent_name": agent_cfg["agent_name"],
                }
                common = {
                    "host": agent_cfg["host"],
                    "framework": agent_cfg["framework"],
                    "model": agent_cfg["model"],
                }
                servers = role_cfg.get("mcp_servers") or []
                if servers:
                    srv = servers[0]
                    srv_name = srv["name"]
                    srv_transport = srv["transport"]
                    # Pin state='active' + last_seen_at=NOW so the
                    # session row reads as live alongside the fresh
                    # event circles.
                    sql = (
                        f"UPDATE sessions SET "
                        f"state='active', "
                        f"last_seen_at=NOW() "
                        f"WHERE session_id='{session_id}'::uuid"
                    )
                    try:
                        subprocess.run(
                            [
                                "docker",
                                "exec",
                                POSTGRES_CONTAINER,
                                "psql",
                                "-U",
                                "flightdeck",
                                "-d",
                                POSTGRES_DB,
                                "-c",
                                sql,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
                        print(
                            f"  warn: mcp-active state pin for {session_id} failed: {exc}",
                            file=sys.stderr,
                        )
                    # Mirror the original extras emit shape from
                    # _post_session_events. Each MCP event lands a
                    # few seconds apart so the swimlane shows them
                    # as a small cluster rather than overlapping.
                    fresh_emits: list[tuple[str, dict[str, Any]]] = [
                        ("mcp_tool_list", {"count": 3}),
                        (
                            "mcp_tool_call",
                            {
                                "tool_name": "echo",
                                "arguments": {"text": "phase5-fixture"},
                                "result": {
                                    "content": [
                                        {"type": "text", "text": "phase5-fixture"},
                                    ],
                                    "isError": False,
                                },
                            },
                        ),
                        # Re-emit the failed mcp_tool_call so the
                        # SessionDrawer's default 100-event window
                        # always carries an MCPErrorIndicator anchor
                        # for T25-16. Each keep-alive cycle adds one
                        # error row; T25-16 asserts >=1 indicator
                        # exists and that NO indicator decorates a
                        # success row, so the keep-alive emission
                        # composes cleanly with the test.
                        (
                            "mcp_tool_call",
                            {
                                "tool_name": "search_database",
                                "arguments": {
                                    "query": "users where status='banned'",
                                },
                                "error": {
                                    "error_type": "invalid_params",
                                    "error_class": "McpError",
                                    "message": (
                                        "Invalid SQL: 'banned' is not a recognized status"
                                    ),
                                    "code": -32602,
                                },
                            },
                        ),
                        ("mcp_resource_list", {"count": 1}),
                        (
                            "mcp_resource_read",
                            {
                                "resource_uri": "mem://demo",
                                "content_bytes": 46,
                                "mime_type": "text/plain",
                                "content": {
                                    "contents": [
                                        {
                                            "uri": "mem://demo",
                                            "mimeType": "text/plain",
                                            "text": (
                                                "hello from the flightdeck reference MCP server"
                                            ),
                                        },
                                    ],
                                },
                            },
                        ),
                        ("mcp_prompt_list", {"count": 1}),
                        (
                            "mcp_prompt_get",
                            {
                                "prompt_name": "greet",
                                "arguments": {"name": "phase5"},
                                "rendered": [
                                    {
                                        "role": "user",
                                        "content": {
                                            "type": "text",
                                            "text": "Please greet phase5.",
                                        },
                                    },
                                    {
                                        "role": "assistant",
                                        "content": {
                                            "type": "text",
                                            "text": "Hello, phase5!",
                                        },
                                    },
                                ],
                            },
                        ),
                    ]
                    for j, (event_type, extras) in enumerate(fresh_emits):
                        # ts placement: each event lands at NOW - (50 -
                        # 8*j) seconds, so the cluster spans roughly
                        # NOW-50s through NOW-10s. The 8s-per-step
                        # spread keeps the six circles distinguishable
                        # in the swimlane. The 50s upper bound leaves
                        # comfortable margin under the 1m (60s) Fleet
                        # swimlane default — even after a few seconds
                        # of seed propagation latency, every event
                        # stays inside the window.
                        ts = _shift_timestamp(-(50 - 8 * j))
                        post_event(
                            make_event(
                                session_id,
                                agent_cfg["flavor"],
                                event_type,
                                timestamp=ts,
                                server_name=srv_name,
                                transport=srv_transport,
                                duration_ms=18 + 4 * j,
                                **extras,
                                **identity,
                                **common,
                            )
                        )

                    # One fresh ``mcp_resource_read`` with an
                    # overflowed body so live verification of the
                    # "Load full response" affordance has data to
                    # exercise. The wire shape mirrors what the
                    # sensor's overflow path produces:
                    # has_content=true and ``content`` carrying the
                    # event_content dict (provider/model/response).
                    # The worker's existing has_content=true branch
                    # then writes an event_content row. Time-stamped
                    # at NOW-2s so it sits at the cluster edge.
                    big_text = "x" * (12 * 1024)  # 12 KiB body
                    overflow_event_content = {
                        "system": None,
                        "messages": [],
                        "tools": None,
                        "response": {
                            "contents": [
                                {
                                    "uri": "mem://big-log",
                                    "mimeType": "text/plain",
                                    "text": big_text,
                                },
                            ],
                        },
                        "input": None,
                        "provider": "mcp",
                        "model": srv_name,
                        "session_id": session_id,
                        "event_id": "",
                        "captured_at": (
                            datetime.now(timezone.utc)
                            .isoformat()
                            .replace("+00:00", "Z")
                        ),
                    }
                    post_event(
                        make_event(
                            session_id,
                            agent_cfg["flavor"],
                            "mcp_resource_read",
                            timestamp=_shift_timestamp(-2),
                            server_name=srv_name,
                            transport=srv_transport,
                            resource_uri="mem://big-log",
                            content_bytes=len(big_text),
                            mime_type="text/plain",
                            duration_ms=42,
                            has_content=True,
                            content=overflow_event_content,
                            **identity,
                            **common,
                        )
                    )
                    backdated += 1
                continue
            if role == "policy-active":
                # Re-emit the three policy enforcement events with
                # timestamp=NOW each seed run so the Fleet sidebar's
                # POLICY EVENTS panel always has live-window-fresh
                # data to render. Without this, the
                # ``_session_is_complete`` idempotency check skips
                # re-emission on subsequent seed runs and the
                # canonical events age out of every Fleet time-range
                # button (max 1h) within hours of the first seed.
                #
                # Parallel rationale to ``mcp-active`` above: the
                # fixture role exists to
                # anchor a UI surface whose data must stay fresh
                # across seed runs. Re-emitting the extras only — not
                # session_start — keeps the worker's UpsertSession ON
                # CONFLICT path untouched on repeat runs.
                #
                # T17 (Investigate POLICY facet, drawer detail
                # strings, severity-ranked dot) reads only event_type
                # + payload shape, both of which match the first-seed
                # payload at lines 362–393 verbatim, so re-emission
                # is contract-equivalent and T17 cannot regress.
                identity = {
                    "agent_type": agent_cfg["agent_type"],
                    "client_type": agent_cfg["client_type"],
                    "user": agent_cfg["user"],
                    "hostname": agent_cfg["hostname"],
                    "agent_name": agent_cfg["agent_name"],
                }
                common = {
                    "host": agent_cfg["host"],
                    "framework": agent_cfg["framework"],
                    "model": agent_cfg["model"],
                }
                # Pin state='active' + last_seen_at=NOW so the session
                # row reads as live alongside the fresh enforcement
                # event circles. Same docker-exec psql pattern
                # fresh-active and mcp-active use.
                sql = (
                    f"UPDATE sessions SET "
                    f"state='active', "
                    f"last_seen_at=NOW() "
                    f"WHERE session_id='{session_id}'::uuid"
                )
                try:
                    subprocess.run(
                        [
                            "docker",
                            "exec",
                            POSTGRES_CONTAINER,
                            "psql",
                            "-U",
                            "flightdeck",
                            "-d",
                            POSTGRES_DB,
                            "-c",
                            sql,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
                    print(
                        f"  warn: policy-active state pin for {session_id} failed: {exc}",
                        file=sys.stderr,
                    )
                # Three enforcement event types, payload shape mirrors
                # the first-seed branch in _post_session_events at
                # lines 362–393. Each event lands a few seconds apart
                # so the swimlane shows them as a small cluster
                # rather than overlapping. NOW-30s / -20s / -10s
                # leaves comfortable margin under the 1m Fleet
                # swimlane domain AND 5+ minute margin for the Rule
                # 40c.1 twice-in-a-row run under the spec's 1h
                # time-range click.
                fresh_policy_emits: list[tuple[str, dict[str, Any]]] = [
                    (
                        "policy_warn",
                        {
                            "source": "server",
                            "threshold_pct": 80,
                            "tokens_used": 8000,
                            "token_limit": 10000,
                        },
                    ),
                    (
                        "policy_degrade",
                        {
                            "source": "server",
                            "threshold_pct": 90,
                            "tokens_used": 9100,
                            "token_limit": 10000,
                            "from_model": "claude-sonnet-4-6",
                            "to_model": "claude-haiku-4-5",
                        },
                    ),
                    (
                        "policy_block",
                        {
                            "source": "server",
                            "threshold_pct": 100,
                            "tokens_used": 10100,
                            "token_limit": 10000,
                            "intended_model": "claude-opus-4-7",
                        },
                    ),
                ]
                for j, (event_type, payload) in enumerate(fresh_policy_emits):
                    ts = _shift_timestamp(-(30 - 10 * j))  # -30, -20, -10
                    post_event(
                        make_event(
                            session_id,
                            agent_cfg["flavor"],
                            event_type,
                            timestamp=ts,
                            **payload,
                            **identity,
                            **common,
                        )
                    )
                backdated += 1
                continue
            # In active-only mode the keep-alive watchdog only refreshes
            # active fixtures — closed/aged/stale rows are write-once at
            # initial seed and don't drift, so re-running the backdate
            # path on every tick is wasted work and could race with
            # tests asserting on those rows.
            if mode != "full":
                continue
            # Generic ``force_state`` opt-in.
            # Any role that declares ``force_state`` in canonical.json
            # gets a backdate with that state, regardless of whether
            # it's one of the legacy aged-closed / stale / ancient-only
            # paths. T40 (L8 fixture, subagent-error → lost) drives
            # this branch; older fixtures still go through the explicit
            # match below.
            explicit_force = role_cfg.get("force_state")
            if explicit_force is None and role not in (
                "aged-closed",
                "stale",
                "ancient-only",
            ):
                continue
            # Force state for deterministic E2E assertions. Letting the
            # reconciler reclassify naturally would flake: the
            # reconciler runs on a timer (see workers postgres.go:543),
            # so test runs that start right after seed may catch
            # aged-closed/stale in state='active' briefly. Tests assert
            # on the UI behaviour per state, so pinning the enum is
            # fine and matches how test_session_states.py:54 handles
            # the same class of fixture.
            if explicit_force is not None:
                forced_state = explicit_force
            elif role == "aged-closed":
                forced_state = "closed"
            elif role == "stale":
                # 3h past last_seen_at is well beyond the 10-min lost
                # threshold. 'lost' is what the reconciler would set on
                # its next pass anyway; pinning it up-front makes the
                # fixture test-stable on a freshly-seeded stack.
                forced_state = "lost"
            elif role == "ancient-only":
                # ancient-only anchor: a session more than 7 days old,
                # outside the sessions list's default window. Forced to
                # 'closed' so the swimlane row reads cleanly
                # (the session_end at -8 days actually emits, but the
                # reconciler hasn't pinned the state yet on a freshly-
                # seeded stack).
                forced_state = "closed"
            else:
                forced_state = None
            _backdate_session(
                session_id=session_id,
                started_offset_sec=int(role_cfg["started_offset_sec"]),
                ended_offset_sec=role_cfg["ended_offset_sec"],
                force_state=forced_state,
                last_seen_offset_sec=role_cfg.get("last_seen_offset_sec"),
            )
            backdated += 1

    # The fan-out coordinator and its open worker runs, pinned together
    # in both modes (see _refresh_fanout).
    backdated += _refresh_fanout(agents_cfg, roles_cfg)

    # The run-glyph lane fixtures, pinned in both modes so they stay at
    # their declared offsets for the whole suite (see _pin_lane_fixtures).
    backdated += _pin_lane_fixtures(agents_cfg, roles_cfg)

    # The Claude Code session reported over OTLP goes in through the
    # OTLP receiver (otlp_seed.py), not POST /v1/events; it is
    # re-pinned active in both modes, like the fresh-class roles above.
    seed_otlp_fixture(INGESTION_URL, API_URL, auth_headers(), mode=mode)

    # Agent-framework runs reported over OTLP GenAI go in through the
    # receiver's trace and log paths and are assembled there
    # (genai_seed.py). They arrive closed, so the keep-alive pass has
    # nothing to re-pin: full mode only.
    if mode == "full":
        seed_genai_fixtures(INGESTION_URL, API_URL, auth_headers())

    print(f"[seed] done — seeded={seeded} skipped={skipped} backdated={backdated}")


def refresh_subagent_events() -> None:
    """Pin every canonical sub-agent fixture's most-recent event to
    NOW − ``SUBAGENT_REFRESH_OFFSET_SEC`` seconds and bump its
    session/agent ``last_seen_at`` to NOW.

    The Playwright keep-alive watchdog (globalSetup.ts) refreshes
    only the active-role fixtures via ``--reseed-active-only``;
    closed sub-agent fixtures (claude-subagent, crewai-researcher /
    -writer, langgraph-research-node / -writer-node, subagent-error,
    subagent-overflow-input, depth-2-middle / -leaf, etc.) carry
    their seed-time timestamps forward forever. After ~1 h of dev-
    stack uptime those events fall outside the swimlane's max 1 h
    window and T56's "every sub-agent row renders at least one
    session circle" assertion reds out against unchanged code — a
    flake by Rule 40c.1.

    This helper is the time-anchor hardener T56 invokes in its
    ``test.beforeAll`` so the assertion is robust to any dev-stack
    age. Three SQL updates per sub-agent fixture, idempotent on
    repeat calls:

      1. ``events``: pin the most-recent row for the session to
         NOW − ``SUBAGENT_REFRESH_OFFSET_SEC``. Anchoring just
         the latest event (rather than re-emitting events) keeps
         event counts stable so the T28-T40 specs that assert
         on specific per-session event counts don't drift.
      2. ``sessions.last_seen_at``: set to NOW so the fleet API
         includes the session in the recent window.
      3. ``agents.last_seen_at``: set to NOW so the swimlane's
         bucket sort keeps the agent's row materialised at the
         default viewport.

    The session's ``state`` is NOT changed — closed fixtures stay
    closed, the swimlane row continues to render its circles
    based on event_timeline rows in the window. The session_id
    derivation matches ``_derive_session_id`` so it is stable
    across runs (uuid5 from agent_name + role).
    """
    with CANONICAL_PATH.open() as fh:
        cfg = json.load(fh)

    roles_cfg: dict[str, dict[str, Any]] = cfg["session_roles"]
    agents_cfg: list[dict[str, Any]] = cfg["agents"]

    # Sub-agent roles are those that declare ``parent_role`` in
    # canonical.json. fresh-subagent-in-window is already covered
    # by the active-only keep-alive (it is the SubAgentConnector
    # T34 anchor and needs its parent emitting a fresh event every
    # cycle); excluding it here avoids double-refresh churn. Roles
    # that declare ``skip_subagent_refresh`` are left alone too: the
    # fan-out workers are pinned by the keep-alive, and the lost
    # worker's extent (started -2 h, last seen -1 h 55 min) would
    # otherwise stretch to NOW whenever T56 ran, at whatever point in
    # a parallel run that is.
    subagent_roles = {
        role
        for role, role_cfg in roles_cfg.items()
        if "parent_role" in role_cfg
        and role != _ROLE_FRESH_SUBAGENT_IN_WINDOW
        and not role_cfg.get("skip_subagent_refresh")
    }

    refreshed = 0
    for agent_cfg in agents_cfg:
        for role in agent_cfg["session_roles"]:
            if role not in subagent_roles:
                continue
            session_id = _derive_session_id(agent_cfg["agent_name"], role)
            # Single multi-statement SQL pass: pin latest event +
            # session + agent in one ``docker exec`` round-trip per
            # fixture. ``session_id`` and the interval operands
            # are the only interpolated values; both are
            # f-string-interpolated rather than psql-bound because
            # they cannot carry SQL syntax — ``session_id`` is a
            # uuid5-derived UUID literal sourced from this script's
            # own deterministic helper, and the interval is a
            # module-level integer constant.
            sql = (
                "UPDATE events "
                f"SET occurred_at = NOW() - INTERVAL '{SUBAGENT_REFRESH_OFFSET_SEC} seconds' "
                f"WHERE session_id = '{session_id}'::uuid "
                "  AND occurred_at = ("
                "    SELECT MAX(occurred_at) FROM events "
                f"    WHERE session_id = '{session_id}'::uuid"
                "  ); "
                "UPDATE sessions SET last_seen_at = NOW() "
                f"WHERE session_id = '{session_id}'::uuid; "
                "UPDATE agents SET last_seen_at = NOW() "
                "WHERE agent_id = ("
                "  SELECT agent_id FROM sessions "
                f"  WHERE session_id = '{session_id}'::uuid"
                ")"
            )
            try:
                result = subprocess.run(
                    [
                        "docker",
                        "exec",
                        POSTGRES_CONTAINER,
                        "psql",
                        "-U",
                        "flightdeck",
                        "-d",
                        POSTGRES_DB,
                        "-c",
                        sql,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=PSQL_EXEC_TIMEOUT_SEC,
                    check=False,
                )
                if result.returncode != 0:
                    print(
                        f"  warn: subagent refresh for "
                        f"{agent_cfg['agent_name']}/{role} "
                        f"({session_id[:8]}) failed: "
                        f"{result.stderr.strip()}",
                        file=sys.stderr,
                    )
                    continue
                refreshed += 1
            except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
                print(
                    f"  warn: subagent refresh for "
                    f"{agent_cfg['agent_name']}/{role} "
                    f"({session_id[:8]}) failed: {exc}",
                    file=sys.stderr,
                )
    # The OTLP fixture's sub-agent child (otlp_seed.py) is a canonical
    # sub-agent row too, created through the OTLP receiver rather than
    # canonical.json.
    if refresh_otlp_child_events(SUBAGENT_REFRESH_OFFSET_SEC):
        refreshed += 1
    print(f"[seed] subagent-events refresh — refreshed={refreshed}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Seed canonical E2E fixtures. Default mode does the full "
            "seed + active-refresh + backdate pass. ``--reseed-active-"
            "only`` runs only the active-role refresh — used by the "
            "Playwright globalSetup keep-alive watchdog so the workers "
            "reconciler doesn't age fresh-class fixtures past "
            "state='active' during long test runs. "
            "``--refresh-subagent-events`` pins every closed sub-agent "
            f"fixture's most-recent event to NOW − {SUBAGENT_REFRESH_OFFSET_SEC} s "
            "so T56's ``every sub-agent row renders at least one "
            "session circle`` assertion is robust to any dev-stack age."
        ),
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--reseed-active-only",
        action="store_true",
        help=(
            "Skip initial seeding, fleet-visibility wait, and "
            "closed/aged/stale backdating. Refresh only the active "
            "roles (fresh-active, error-active, mcp-active, "
            "policy-active, the connector anchors, the fan-out "
            "group and the run-glyph lane fixtures). Idempotent and "
            "safe to call repeatedly."
        ),
    )
    mode_group.add_argument(
        "--refresh-subagent-events",
        action="store_true",
        help=(
            "Skip seeding entirely. Pin every closed sub-agent "
            f"fixture's most-recent event to NOW − "
            f"{SUBAGENT_REFRESH_OFFSET_SEC} s and bump its session + "
            "agent last_seen_at to NOW. Used by T56 in test.beforeAll "
            "to harden the 1-h time-window assertion against dev-stack "
            "age, and by T113 when its sub-agents are not among the "
            "agents seen most recently, the ones the Agents page loads. "
            "Idempotent."
        ),
    )
    args = parser.parse_args()
    try:
        if args.refresh_subagent_events:
            refresh_subagent_events()
        else:
            mode = "active-only" if args.reseed_active_only else "full"
            seed(mode=mode)
    except Exception as exc:
        print(f"[seed] FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
