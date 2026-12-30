"""The credentials a request gives hosted tools never reach the database.

``init()`` and ``patch()`` against the dev stack, the SDKs' own clients, the
providers mocked at the HTTP boundary with respx: sensor -> ingestion ->
NATS -> workers -> database -> query API run for real. The provider gets an
MCP server's token, headers and URL, a container's domain secret and a search
API's key as the caller wrote them; the stored row, its content and what
``GET /v1/events/:id/content`` serves hold none of them, and with capture off
there is no content at all.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import urllib.error
import urllib.request
import uuid
from typing import TYPE_CHECKING, Any

import flightdeck_sensor
import httpx
import openai
import pytest
import respx

from .conftest import (
    API_URL,
    INGESTION_URL,
    TOKEN,
    auth_headers,
    delete_flavor_data,
    query_rows,
    wait_until,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

HAS_INTERACTIONS = (
    importlib.util.find_spec("google") is not None
    and importlib.util.find_spec("google.genai") is not None
    and importlib.util.find_spec("google.genai._gaos") is not None
)

PASSWORD = "e2e-password-7f3a91"
KEY = "e2e-querykey-91bc27"
BEARER = "e2e-bearer-5d20e4"
HEADER = "e2e-header-c4e815"
OAUTH = "e2e-oauth-2b6f73"
DOMAIN_SECRET = "e2e-domainsecret-0d17ac"
API_KEY = "e2e-apikey-e53b08"
SECRETS = (PASSWORD, KEY, BEARER, HEADER, OAUTH, DOMAIN_SECRET, API_KEY)
URL = f"https://user:{PASSWORD}@mcp.example.com/mcp?api_key={KEY}"
HEADERS = {"Authorization": f"Bearer {BEARER}", "X-Api-Key": HEADER}
# What is stored of the two.
SHOWN_URL = "https://mcp.example.com/mcp"
SHOWN_HEADERS = {"Authorization": "<redacted>", "X-Api-Key": "<redacted>"}



def _container(secret: str) -> dict[str, Any]:
    entry = {"domain": "api.example.com", "name": "API_KEY", "value": secret}
    policy = {
        "type": "allowlist",
        "allowed_domains": ["api.example.com"],
        "domain_secrets": [entry],
    }
    return {
        "type": "code_interpreter",
        "container": {"type": "auto", "network_policy": policy},
    }


def _search(key: str) -> dict[str, Any]:
    return {
        "type": "retrieval",
        "retrieval_types": ["exa_ai_search"],
        "exa_ai_search_config": {"api_key": key, "custom_config": {"numResults": 3}},
    }


OPENAI_TOOL = {
    "type": "mcp",
    "server_label": "docs",
    "server_url": URL,
    "authorization": OAUTH,
    "headers": HEADERS,
    "allowed_tools": ["search"],
    "require_approval": "never",
}
OPENAI_STORED = {
    **OPENAI_TOOL,
    "server_url": SHOWN_URL,
    "authorization": "<redacted>",
    "headers": SHOWN_HEADERS,
}
OPENAI_TOOLS = [OPENAI_TOOL, _container(DOMAIN_SECRET)]
GEMINI_TOOL = {"type": "mcp_server", "name": "docs", "url": URL, "headers": HEADERS}
GEMINI_STORED = {**GEMINI_TOOL, "url": SHOWN_URL, "headers": SHOWN_HEADERS}
GEMINI_TOOLS = [GEMINI_TOOL, _search(API_KEY)]
# How long an event takes to reach the database through the stack.
LANDED_S = 20.0


class Providers:
    """The mock APIs. Their answers repeat the request's tools."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        # What the provider says in refusing the request, if it does.
        self.refusal: str | None = None

    def openai(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.sent.append(body)
        if self.refusal is not None:
            error = {"message": self.refusal, "type": "invalid_request_error"}
            return httpx.Response(400, json={"error": error})
        text = {"type": "output_text", "text": "hello", "annotations": []}
        message = {
            "type": "message",
            "id": "msg_1",
            "status": "completed",
            "role": "assistant",
            "content": [text],
        }
        answer = {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "model": body["model"],
            "status": "completed",
            "output": [message],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": body["tools"],
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        }
        return httpx.Response(200, json=answer)

    def gemini(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.sent.append(body)
        text = {"type": "text", "text": "hello"}
        answer = {
            "id": "int_1",
            "object": "interaction",
            "model": body["model"],
            "status": "completed",
            "steps": [{"type": "model_output", "content": [text]}],
            "tools": body["tools"],
            "usage": {"total_input_tokens": 3, "total_output_tokens": 2, "total_tokens": 5},
        }
        return httpx.Response(200, json=answer)


@pytest.fixture
def providers() -> Iterator[Providers]:
    apis = Providers()
    with respx.mock(assert_all_called=False) as router:
        router.post("https://api.openai.com/v1/responses").mock(side_effect=apis.openai)
        router.post(
            url__regex=r"https://generativelanguage\.googleapis\.com/.*/interactions$"
        ).mock(side_effect=apis.gemini)
        yield apis


@pytest.fixture
def flavor() -> Iterator[str]:
    name = f"e2e-tool-credentials-{uuid.uuid4().hex[:10]}"
    os.environ["AGENT_FLAVOR"] = name
    with contextlib.suppress(Exception):
        flightdeck_sensor.teardown()
    try:
        yield name
    finally:
        with contextlib.suppress(Exception):
            flightdeck_sensor.teardown()
        os.environ.pop("AGENT_FLAVOR", None)
        delete_flavor_data(name)


def _ask_openai() -> None:
    client = openai.OpenAI(api_key="test-key", max_retries=0)
    client.responses.create(model="gpt-4o-mini", input="hi", tools=OPENAI_TOOLS)


def _ask_gemini() -> None:
    from google import genai

    client = genai.Client(api_key="test-key")
    client.interactions.create(model="gemini-3.1-flash-lite", input="hi", tools=GEMINI_TOOLS)


def _landed_call(flavor: str, *, capture: bool) -> dict[str, Any]:
    found: list[dict[str, Any]] = []

    def _landed() -> bool:
        nonlocal found
        found = query_rows(
            "SELECT * FROM events WHERE flavor = :'flavor' AND event_type = 'post_call'",
            flavor=flavor,
        )
        return bool(found)

    wait_until(_landed, timeout=LANDED_S, msg=f"no post_call for {flavor}")
    (row,) = found
    assert bool(row["has_content"]) is capture
    return row


def _content(event_id: Any) -> dict[str, Any] | None:
    request = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content", headers=auth_headers()
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            body: dict[str, Any] = json.loads(resp.read())
            return body
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def _without_nulls(value: Any) -> Any:
    """The SDK's dump of an answer adds the fields the provider left out."""
    if isinstance(value, dict):
        return {k: _without_nulls(v) for k, v in value.items() if v is not None}
    return [_without_nulls(v) for v in value] if isinstance(value, list) else value


PROVIDERS = [
    pytest.param(
        _ask_openai,
        [OPENAI_STORED, _container("<redacted>")],
        (PASSWORD, KEY, BEARER, HEADER, OAUTH, DOMAIN_SECRET),
        id="openai",
    ),
    pytest.param(
        _ask_gemini,
        [GEMINI_STORED, _search("<redacted>")],
        (PASSWORD, KEY, BEARER, HEADER, API_KEY),
        id="gemini-interactions",
        marks=pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here"),
    ),
]


@pytest.mark.parametrize("capture", [True, False], ids=["capture-on", "capture-off"])
@pytest.mark.parametrize(("ask", "stored", "given"), PROVIDERS)
def test_no_credential_of_a_hosted_tool_is_stored(
    providers: Providers,
    flavor: str,
    ask: Callable[[], None],
    stored: list[dict[str, Any]],
    given: tuple[str, ...],
    capture: bool,
) -> None:
    flightdeck_sensor.init(
        server=INGESTION_URL, token=TOKEN, capture_prompts=capture, agent_type="coding"
    )
    flightdeck_sensor.patch(quiet=True)
    ask()

    received = json.dumps(providers.sent[0]["tools"])
    assert [value for value in given if value not in received] == []

    event = _landed_call(flavor, capture=capture)
    rows = query_rows("SELECT * FROM event_content WHERE event_id = :'id'", id=str(event["id"]))
    content = _content(event["id"])
    everything = json.dumps([event, rows, content], default=str)
    assert [value for value in SECRETS if value in everything] == []

    if not capture:
        assert rows == []
        assert content is None
        return
    assert content is not None
    assert content["tools"] == stored
    assert _without_nulls(content["response"]["tools"]) == stored


@pytest.mark.parametrize("capture", [True, False], ids=["capture-on", "capture-off"])
def test_a_refusal_that_quotes_the_request_is_stored_without_them(
    providers: Providers, flavor: str, capture: bool
) -> None:
    """The error's text is on the event's row, not in its content."""
    providers.refusal = f"Invalid 'tools[0]': {URL} {HEADER} {DOMAIN_SECRET}"
    flightdeck_sensor.init(
        server=INGESTION_URL, token=TOKEN, capture_prompts=capture, agent_type="coding"
    )
    flightdeck_sensor.patch(quiet=True)
    with pytest.raises(openai.BadRequestError) as raised:
        _ask_openai()
    assert providers.refusal in raised.value.message

    found: list[dict[str, Any]] = []

    def _landed() -> bool:
        nonlocal found
        found = query_rows(
            "SELECT * FROM events WHERE flavor = :'flavor' AND event_type = 'llm_error'",
            flavor=flavor,
        )
        return bool(found)

    wait_until(_landed, timeout=LANDED_S, msg=f"no llm_error for {flavor}")
    everything = json.dumps(found, default=str)
    assert [value for value in SECRETS if value in everything] == []
    text = found[0]["payload"]["error"]["error_message"]
    if capture:
        assert f"Invalid 'tools[0]': {SHOWN_URL} <redacted> <redacted>" in text
    else:
        assert text == "BadRequestError"
