"""The credentials of a hosted MCP server -- what is stored of a request that
names an MCP server for the provider to connect to, against the real APIs and
the dev stack.

One OpenAI Responses call with an ``mcp`` tool and one Gemini Interactions
call with an ``mcp_server`` tool. Both name a public MCP server that asks for
no credentials (DeepWiki's), and give it invented ones: a password and a key
in the URL, a key in each of two headers and, for OpenAI, an OAuth token.
Checked through the API with capture on: neither the event nor its content
holds one of them, wherever it is looked for, the tools the provider repeats
in its response included; each header value and the token is ``<redacted>``;
the URL has lost its user-info and query; and the rest of the tool is stored
as it was sent.

A section without its key (``OPENAI_API_KEY``; ``GEMINI_API_KEY`` or
``GOOGLE_API_KEY``) or its SDK (``openai``; ``google-genai`` 2.9 or later) is
skipped; exits 2 (SKIP) when both are. Live spend: two short calls, on
``gpt-4o-mini`` and ``gemini-3.1-flash-lite``, well under a cent.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import uuid
from typing import TYPE_CHECKING, Any

import flightdeck_sensor

from _helpers import (
    GEMINI_TIMEOUT_S,
    MS_PER_S,
    fetch_event_content,
    fetch_events_for_session,
    init_sensor,
    print_result,
    wait_for_dev_stack,
)

if TYPE_CHECKING:
    from collections.abc import Callable

FLAVOR = "playground-mcp-server-credentials"
OPENAI_MODEL = "gpt-4o-mini"
GEMINI_MODEL = "gemini-3.1-flash-lite"
QUESTION = "Say hi in one word. Use no tool."
# OpenAI asks the server for its tools before the model answers, which takes a
# few seconds; with a Gemini call of GEMINI_TIMEOUT_S beside it a call of this
# length still fits run_all.py's 180 s.
OPENAI_TIMEOUT_S = 60
# The smallest limit the Responses API takes; one word needs no more.
MAX_TOKENS = 16

SERVER = "mcp.deepwiki.com/mcp"
# Invented, and unlike anything else in a call, so that a search finds them.
PASSWORD = "invented-password-7f3a91"
KEY = "invented-query-key-91bc27"
FIRST_HEADER = "invented-header-c4e815"
SECOND_HEADER = "invented-header-5d20e4"
OAUTH_TOKEN = "invented-oauth-token-2b6f73"
CREDENTIALS = (PASSWORD, KEY, FIRST_HEADER, SECOND_HEADER, OAUTH_TOKEN)
URL = f"https://user:{PASSWORD}@{SERVER}?api_key={KEY}"
HEADERS = {"X-Api-Key": FIRST_HEADER, "X-Tenant-Key": SECOND_HEADER}
# What is stored in their place.
STORED_URL = f"https://{SERVER}"
STORED = "<redacted>"
STORED_HEADERS = dict.fromkeys(HEADERS, STORED)

OPENAI_TOOL = {
    "type": "mcp",
    "server_label": "deepwiki",
    "server_url": URL,
    "authorization": OAUTH_TOKEN,
    "headers": HEADERS,
    "allowed_tools": ["read_wiki_structure"],
    "require_approval": "never",
}
OPENAI_STORED = {
    **OPENAI_TOOL,
    "server_url": STORED_URL,
    "authorization": STORED,
    "headers": STORED_HEADERS,
}
GEMINI_TOOL = {"type": "mcp_server", "name": "deepwiki", "url": URL, "headers": HEADERS}
GEMINI_STORED = {**GEMINI_TOOL, "url": STORED_URL, "headers": STORED_HEADERS}


def _check(label: str, ok: bool, detail: str) -> None:
    print_result(label, ok, 0, detail)
    if not ok:
        raise AssertionError(f"{label}: {detail}")


def _ask_openai() -> str:
    import openai

    client = openai.OpenAI(timeout=OPENAI_TIMEOUT_S, max_retries=0)
    answer = client.responses.create(
        model=OPENAI_MODEL,
        input=QUESTION,
        max_output_tokens=MAX_TOKENS,
        tools=[OPENAI_TOOL],  # type: ignore[list-item]
    )
    (repeated,) = answer.model_dump()["tools"]
    # What the caller gets is OpenAI's own answer.
    as_sent = repeated["server_url"] == URL
    return f"{answer.output_text!r}; OpenAI repeats the URL as sent: {as_sent}"


def _ask_gemini(api_key: str) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_S * MS_PER_S)
    )
    answer = client.interactions.create(model=GEMINI_MODEL, input=QUESTION, tools=[GEMINI_TOOL])
    return f"status {answer.status}"


def _section(name: str, ask: Callable[[], str], stored: dict[str, Any]) -> None:
    """One call in a session of its own, and what was stored of it."""
    session_id = str(uuid.uuid4())
    init_sensor(session_id, flavor=FLAVOR)
    flightdeck_sensor.patch(quiet=True)
    print(f"[playground:53_mcp_server_credentials] {name}: session_id={session_id}")
    try:
        t0 = time.monotonic()
        detail = ask()
        print_result(f"{name} call", True, int((time.monotonic() - t0) * MS_PER_S), detail)
    finally:
        flightdeck_sensor.teardown()

    events = fetch_events_for_session(session_id, expect_event_types=["post_call"])
    post_calls = [e for e in events if e["event_type"] == "post_call"]
    _check(f"{name}: the call is reported", len(post_calls) == 1, f"{len(post_calls)} post_call")
    (post_call,) = post_calls
    content = fetch_event_content(post_call["id"])
    text = json.dumps([events, content])
    found = [value for value in CREDENTIALS if value in text]
    _check(f"{name}: no event and no content holds a credential", not found, f"found: {found}")
    tools = content["tools"]
    _check(f"{name}: the rest of the tool is stored as sent", tools == [stored], json.dumps(tools))
    print(
        f"    tokens {post_call.get('tokens_input')} in, {post_call.get('tokens_output')} out"
        f" ({post_call.get('model')})"
    )


def main() -> None:
    gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    sections: list[tuple[str, Callable[[], str], dict[str, Any]]] = []
    if os.environ.get("OPENAI_API_KEY") and importlib.util.find_spec("openai"):
        sections.append(("OpenAI Responses", _ask_openai, OPENAI_STORED))
    else:
        print("SKIP OpenAI Responses: needs OPENAI_API_KEY and openai", file=sys.stderr)
    # find_spec raises when a parent package is missing.
    has_genai = importlib.util.find_spec("google") and importlib.util.find_spec("google.genai")
    if gemini_key and has_genai and importlib.util.find_spec("google.genai._gaos"):
        key = gemini_key
        sections.append(("Gemini Interactions", lambda: _ask_gemini(key), GEMINI_STORED))
    else:
        print(
            "SKIP Gemini Interactions: needs GEMINI_API_KEY (or GOOGLE_API_KEY)"
            " and google-genai 2.9 or later",
            file=sys.stderr,
        )
    if not sections:
        sys.exit(2)
    wait_for_dev_stack()
    for section in sections:
        _section(*section)


if __name__ == "__main__":
    main()
