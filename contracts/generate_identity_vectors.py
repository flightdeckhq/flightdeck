"""Regenerate contracts/identity_vectors.json from the Python sensor.

The sensor's derivation (flightdeck_sensor.core.agent_id) is canonical.
The plugin (plugin/tests/identity_vectors.test.mjs), the Go ingestion
port (ingestion/identity/identity_test.go) and the sensor itself
(sensor/tests/unit/test_identity_vectors.py) each assert every vector, so
a change to one implementation that the others do not share fails a test.

Run from the repository root with the sensor's environment:

    sensor/.venv/bin/python contracts/generate_identity_vectors.py \\
        > contracts/identity_vectors.json
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sensor"))

from flightdeck_sensor.core.agent_id import (  # noqa: E402
    NAMESPACE_FLIGHTDECK,
    derive_agent_id,
)

NS = str(NAMESPACE_FLIGHTDECK)

UUID5_NAMES = [
    "flightdeck://otlp/claude-code/session/898e9d82-4172-4be8-88e7-1df336742e10",
    "flightdeck://otlp/claude-code/session/898e9d82-4172-4be8-88e7-1df336742e10/aad3b518eff5ab279",
    "flightdeck://otlp/claude-code/event/898e9d82-4172-4be8-88e7-1df336742e10/api_request/14/1793534465960000000",
    "flightdeck:subagent://11111111-2222-4333-8444-555555555555/toolu_01",
    "",
    "flightdeck://unicode/naïve-ü-日本",
]

# A session, a sub-agent and an event of each coding agent whose ids follow
# the one recipe (ARCHITECTURE.md, Identity model). Keyed by the agent's
# name in its ids, its client_type with "-" for "_". The ids inside the
# names are invented, in the form each agent gives its own.
#
# A sub-agent of Codex, OpenCode or Cursor has a session id of its own; one
# of Gemini CLI or Copilot is named by its agent id below the session's.
CODING_AGENT_NAMES = {
    "codex": [
        "session/019b51c4-7d20-7a31-9c55-2f4e6a8b0c1d",
        "session/019b51c4-9e42-7f06-8a17-5d3c1b2a4f60",
        "event/019b51c4-7d20-7a31-9c55-2f4e6a8b0c1d/codex.sse_event/1798190405123456789/response.completed",
    ],
    "opencode": [
        "session/ses_2abddfa01ffeQm4TzK8wPn6RsV",
        "session/ses_2abdd8c37ffeH2bXy9LdGj5CkW",
        "event/ses_2abddfa01ffeQm4TzK8wPn6RsV/evt_2abddfa1c001pT7uVx3YzA9bCd/post_call",
    ],
    "gemini-cli": [
        "session/5b0f3c9e-61d7-4a28-b3f4-7e9a1c2d5f80",
        "session/5b0f3c9e-61d7-4a28-b3f4-7e9a1c2d5f80/k3x9qa",
        "event/5b0f3c9e-61d7-4a28-b3f4-7e9a1c2d5f80/gemini_cli.api_response/1798190405123000000"
        "/5b0f3c9e-61d7-4a28-b3f4-7e9a1c2d5f80########1/00f067aa0ba902b7/0",
    ],
    "copilot": [
        "session/c7d2e4f6-1a3b-4c5d-8e9f-0a1b2c3d4e5f",
        "session/c7d2e4f6-1a3b-4c5d-8e9f-0a1b2c3d4e5f/a8f764e3-4afa-4be0-99f9-f8aee5d00134",
        "event/c7d2e4f6-1a3b-4c5d-8e9f-0a1b2c3d4e5f/3f9b8a70-52c1-4d6e-9b04-6e1d7c8f2a35/tool_call",
    ],
    "cursor": [
        "session/bc-9d8c7b6a-5f4e-4d3c-a2b1-0f9e8d7c6b5a",
        "session/71e0c5d2-3b4a-4f69-8d7c-2a1b0c9d8e7f",
        "event/bc-9d8c7b6a-5f4e-4d3c-a2b1-0f9e8d7c6b5a/0a79983a-0da9-4631-ac56-f4a8a97519f5"
        "/tool_call/toolu_01A2b3C4d5E6f7G8h9J0kLmN",
    ],
}

_BASE = {
    "agent_type": "coding",
    "user": "alice",
    "hostname": "build-01",
    "client_type": "claude_code",
    "agent_name": "alice@build-01",
}

AGENTS = [
    # The locked vector ARCHITECTURE.md (Agent identity) quotes.
    {
        "agent_type": "coding",
        "user": "alice",
        "hostname": "Build-01",
        "client_type": "claude_code",
        "agent_name": "alice@Build-01",
        "agent_role": None,
    },
    {
        "agent_type": "coding",
        "user": "user@example.com",
        "hostname": "unknown",
        "client_type": "claude_code",
        "agent_name": "user@example.com@unknown",
        "agent_role": None,
    },
    {
        "agent_type": "coding",
        "user": "user@example.com",
        "hostname": "unknown",
        "client_type": "claude_code",
        "agent_name": "user@example.com@unknown",
        "agent_role": "general-purpose",
    },
    {**_BASE, "agent_role": "  Explore  "},
    {
        "agent_type": "production",
        "user": "svc",
        "hostname": "pod-7",
        "client_type": "flightdeck_sensor",
        "agent_name": "svc@pod-7",
        "agent_role": "   ",
    },
    {
        "agent_type": "coding",
        "user": "unknown",
        "hostname": "unknown",
        "client_type": "claude_code",
        "agent_name": "unknown@unknown",
        "agent_role": "",
    },
    # Roles whose ends Python's str.strip(), Go's strings.TrimSpace and
    # JavaScript's trim() treat differently: the ASCII separators
    # U+001C..U+001F (stripped by Python only), U+0085 (not by
    # JavaScript) and U+FEFF (by JavaScript only). str.strip() is the
    # definition.
    {**_BASE, "agent_role": "\x1cExplore\x1f"},
    {**_BASE, "agent_role": "\x85Explore　"},
    {**_BASE, "agent_role": "﻿Explore﻿"},
    {**_BASE, "agent_role": "\x1d\x1e"},
]


def main() -> None:
    out = {
        "about": (
            "Identity derivation vectors, generated from the Python sensor "
            "(flightdeck_sensor.core.agent_id) by "
            "contracts/generate_identity_vectors.py. "
            "The sensor, the Go ingestion port and the Claude Code plugin each assert "
            "every id, and that their role trim removes exactly role_trim_code_points "
            "(what Python's str.strip() removes)."
        ),
        "namespace_flightdeck": NS,
        "uuid5": [
            {"namespace": NS, "name": n, "uuid": str(uuid.uuid5(uuid.UUID(NS), n))}
            for n in UUID5_NAMES
            + [
                f"flightdeck://{agent}/{name}"
                for agent, names in CODING_AGENT_NAMES.items()
                for name in names
            ]
        ]
        + [
            {"namespace": str(uuid.NAMESPACE_DNS), "name": "flightdeck.dev", "uuid": NS}
        ],
        "agent_id": [{**a, "agent_id": str(derive_agent_id(**a))} for a in AGENTS],
        "role_trim_code_points": [
            i for i in range(0x110000) if ("a" + chr(i)).strip() == "a"
        ],
    }
    print(json.dumps(out, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
