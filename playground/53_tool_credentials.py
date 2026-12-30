"""The credentials of hosted tools -- what is stored of a request that hands
its provider a credential for a tool the provider runs, against the real APIs
and the dev stack.

Five calls, each with invented credentials:

* OpenAI Responses with an ``mcp`` tool, and Gemini Interactions with an
  ``mcp_server`` tool. Both name a public MCP server that asks for no
  credentials (DeepWiki's) and give it a password and a key in the URL, a key
  in each of two headers and, for OpenAI, an OAuth token.
* OpenAI Responses with a code interpreter whose container may call one
  domain, with a secret for it.
* Gemini Interactions with a search through Exa, with an API key.
* Gemini Interactions with an ``mcp_server`` tool whose headers are written
  wrong. google-genai refuses the arguments itself, sends nothing, and quotes
  them in its error, the key included.

Checked through the API with capture on: neither the event nor its content
holds one of them, wherever it is looked for, the tools the provider repeats
in its response included; ``<redacted>`` stands for each; the URL has lost
its user-info and query; and the rest of the tool is stored as it was sent.

An account can be refused the container and the search (OpenAI's containers
need an organization that allows them network access, and Google has Exa on
Vertex AI only). A refused call has no content to check: its ``llm_error`` is
looked through instead, and the line says REFUSED, and what the error quoted.

A section without its key (``OPENAI_API_KEY``; ``GEMINI_API_KEY`` or
``GOOGLE_API_KEY``) or its SDK (``openai``; ``google-genai`` 2.9 or later) is
skipped; exits 2 (SKIP) when both are. Live spend: at most four short calls,
on ``gpt-4o-mini`` and ``gemini-3.1-flash-lite``, well under a cent, and
OpenAI's fee for one container where it is allowed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import uuid
from typing import Any, NamedTuple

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

FLAVOR = "playground-tool-credentials"
OPENAI_MODEL = "gpt-4o-mini"
GEMINI_MODEL = "gemini-3.1-flash-lite"
QUESTION = "Say hi in one word. Use no tool."
# OpenAI asks an MCP server for its tools before the model answers, which takes
# a few seconds. Two calls of this length and two of GEMINI_TIMEOUT_S fit
# run_all.py's 180 s.
OPENAI_TIMEOUT_S = 40
# The smallest limit the Responses API takes; one word needs no more.
MAX_TOKENS = 16
# The HTTP status of a request the account may not make.
REFUSED_STATUS = 400

SERVER = "mcp.deepwiki.com/mcp"
# Invented, and unlike anything else in a call, so that a search finds them.
PASSWORD = "invented-password-7f3a91"
KEY = "invented-query-key-91bc27"
FIRST_HEADER = "invented-header-c4e815"
SECOND_HEADER = "invented-header-5d20e4"
OAUTH_TOKEN = "invented-oauth-token-2b6f73"
DOMAIN_SECRET = "invented-domain-secret-0d17ac"
SEARCH_KEY = "invented-search-key-e53b08"
CREDENTIALS = (
    PASSWORD,
    KEY,
    FIRST_HEADER,
    SECOND_HEADER,
    OAUTH_TOKEN,
    DOMAIN_SECRET,
    SEARCH_KEY,
)
URL = f"https://user:{PASSWORD}@{SERVER}?api_key={KEY}"
HEADERS = {"X-Api-Key": FIRST_HEADER, "X-Tenant-Key": SECOND_HEADER}
# What is stored in their place.
STORED_URL = f"https://{SERVER}"
STORED = "<redacted>"
STORED_HEADERS = dict.fromkeys(HEADERS, STORED)


def _openai_mcp(url: str, token: str, headers: dict[str, str]) -> dict[str, Any]:
    return {
        "type": "mcp",
        "server_label": "deepwiki",
        "server_url": url,
        "authorization": token,
        "headers": headers,
        "allowed_tools": ["read_wiki_structure"],
        "require_approval": "never",
    }


def _container(secret: str) -> dict[str, Any]:
    entry = {"domain": "example.com", "name": "API_KEY", "value": secret}
    policy = {"type": "allowlist", "allowed_domains": ["example.com"], "domain_secrets": [entry]}
    return {"type": "code_interpreter", "container": {"type": "auto", "network_policy": policy}}


def _gemini_mcp(url: str, headers: dict[str, str]) -> dict[str, Any]:
    return {"type": "mcp_server", "name": "deepwiki", "url": url, "headers": headers}


def _exa(key: str) -> dict[str, Any]:
    return {
        "type": "retrieval",
        "retrieval_types": ["exa_ai_search"],
        "exa_ai_search_config": {"api_key": key},
    }


class Call(NamedTuple):
    """One call: the tool it sends, and what is to be stored of it."""

    name: str
    tool: dict[str, Any]
    stored: dict[str, Any]
    may_be_refused: bool = False


OPENAI_CALLS = [
    Call(
        "OpenAI mcp",
        _openai_mcp(URL, OAUTH_TOKEN, HEADERS),
        _openai_mcp(STORED_URL, STORED, STORED_HEADERS),
    ),
    Call(
        "OpenAI container domain secret",
        _container(DOMAIN_SECRET),
        _container(STORED),
        may_be_refused=True,
    ),
]
GEMINI_CALLS = [
    Call("Gemini mcp_server", _gemini_mcp(URL, HEADERS), _gemini_mcp(STORED_URL, STORED_HEADERS)),
    Call("Gemini Exa search", _exa(SEARCH_KEY), _exa(STORED), may_be_refused=True),
    # A list where a text belongs.
    Call(
        "Gemini headers written wrong",
        _gemini_mcp(URL, {"X-Api-Key": [FIRST_HEADER]}),  # type: ignore[dict-item]
        {},
        may_be_refused=True,
    ),
]


def _check(label: str, ok: bool, detail: str) -> None:
    print_result(label, ok, 0, detail)
    if not ok:
        raise AssertionError(f"{label}: {detail}")


def _ask_openai(tool: dict[str, Any]) -> str:
    import openai

    client = openai.OpenAI(timeout=OPENAI_TIMEOUT_S, max_retries=0)
    answer = client.responses.create(
        model=OPENAI_MODEL,
        input=QUESTION,
        max_output_tokens=MAX_TOKENS,
        tools=[tool],  # type: ignore[list-item]
    )
    # What the caller gets is OpenAI's own answer, URL and all.
    repeated = [value for value in CREDENTIALS if value in answer.model_dump_json()]
    return f"{answer.output_text!r}; OpenAI repeats of what was sent: {repeated}"


def _ask_gemini(tool: dict[str, Any]) -> str:
    from google import genai
    from google.genai import types

    key = os.environ.get("GEMINI_API_KEY") or os.environ["GOOGLE_API_KEY"]
    options = types.HttpOptions(timeout=GEMINI_TIMEOUT_S * MS_PER_S)
    client = genai.Client(api_key=key, http_options=options)
    answer = client.interactions.create(model=GEMINI_MODEL, input=QUESTION, tools=[tool])
    return f"status {answer.status}"


def _run(call: Call, ask: Any) -> None:
    """The call in a session of its own, and what was stored of it."""
    session_id = str(uuid.uuid4())
    init_sensor(session_id, flavor=FLAVOR)
    flightdeck_sensor.patch(quiet=True)
    print(f"[playground:53_tool_credentials] {call.name}: session_id={session_id}")
    refused = False
    t0 = time.monotonic()
    try:
        detail = ask(call.tool)
    except Exception as exc:
        # The SDK's own refusal is a ValueError (pydantic's).
        is_refusal = getattr(exc, "status_code", None) == REFUSED_STATUS
        if not call.may_be_refused or not (is_refusal or isinstance(exc, ValueError)):
            raise
        refused = True
        quoted = [value for value in CREDENTIALS if value in str(exc)]
        detail = f"REFUSED, so no content is stored; the error quotes {quoted}: {str(exc)[:120]!r}"
    finally:
        flightdeck_sensor.teardown()
    print_result(f"{call.name}: call", True, int((time.monotonic() - t0) * MS_PER_S), detail)

    outcome = "llm_error" if refused else "post_call"
    events = fetch_events_for_session(session_id, expect_event_types=[outcome])
    outcomes = [e for e in events if e["event_type"] == outcome]
    _check(f"{call.name}: reported", len(outcomes) == 1, f"{len(outcomes)} {outcome}")
    content = None if refused else fetch_event_content(outcomes[0]["id"])
    text = json.dumps([events, content])
    found = [value for value in CREDENTIALS if value in text]
    _check(f"{call.name}: nothing stored holds a credential", not found, f"found: {found}")
    if content is not None:
        tools = content["tools"]
        same = tools == [call.stored]
        _check(f"{call.name}: the rest is stored as sent", same, json.dumps(tools))


def main() -> None:
    has_gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    calls: list[tuple[Call, Any]] = []
    if os.environ.get("OPENAI_API_KEY") and importlib.util.find_spec("openai"):
        calls += [(call, _ask_openai) for call in OPENAI_CALLS]
    else:
        print("SKIP OpenAI: needs OPENAI_API_KEY and openai", file=sys.stderr)
    # find_spec raises when a parent package is missing.
    has_genai = importlib.util.find_spec("google") and importlib.util.find_spec("google.genai")
    if has_gemini_key and has_genai and importlib.util.find_spec("google.genai._gaos"):
        calls += [(call, _ask_gemini) for call in GEMINI_CALLS]
    else:
        print(
            "SKIP Gemini: needs GEMINI_API_KEY (or GOOGLE_API_KEY) and google-genai 2.9 or later",
            file=sys.stderr,
        )
    if not calls:
        sys.exit(2)
    wait_for_dev_stack()
    for call, ask in calls:
        _run(call, ask)


if __name__ == "__main__":
    main()
