"""The credentials a request gives hosted tools are not stored.

A request can hand its provider a credential so that a tool the provider
runs can reach something: an MCP server's token, headers and URL, the key of
a search API, a secret for a domain a container may call. With capture on
the request is stored as the provider received it, except for these
(ARCHITECTURE.md, Content Capture > Credentials for hosted tools).

Each path is driven through the real SDK over a mocked provider at the HTTP
boundary, which repeats the request's tools in its answer as they were sent.
The checks are the same for all: no event holds one of the values anywhere,
the stored tools are the sent ones but for them, the provider received the
values, and the caller's own objects still hold them.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import dataclasses
import importlib
import importlib.util
import inspect
import json
import logging
import pathlib
import pickle
import re
import types
from importlib.metadata import version
from typing import TYPE_CHECKING, Any, NamedTuple, get_args, get_type_hints
from urllib.parse import quote

import httpx
import openai
import pydantic
import pytest

import flightdeck_sensor
from flightdeck_sensor.core.session import subagent_error
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor import base, tool_credentials
from flightdeck_sensor.interceptor.anthropic import (
    patch_anthropic_classes,
    unpatch_anthropic_classes,
)
from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes
from flightdeck_sensor.interceptor.tool_credentials import (
    credentials_given,
    without_tool_credentials,
)

from .test_one_shot_iterables import _events, _session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

try:
    import litellm
except ImportError:  # no wheel for the newest Python yet
    litellm = None  # type: ignore[assignment]

HAS_GENAI = (
    importlib.util.find_spec("google.genai") is not None
    if (importlib.util.find_spec("google") is not None)
    else False
)
HAS_INTERACTIONS = HAS_GENAI and importlib.util.find_spec("google.genai._gaos") is not None
if HAS_GENAI:
    from google.genai import types as genai_types
HAS_GENAI_SERVERS = HAS_GENAI and hasattr(genai_types, "McpServer")
HAS_EXA = HAS_GENAI and hasattr(genai_types, "ToolExaAiSearch")
HAS_MAPS_API_KEY = HAS_GENAI and "api_key" in genai_types.AuthConfig.model_fields

PASSWORD = "PASSWORD-7f3a91"
KEY = "QUERYKEY-91bc27"
BEARER = "BEARER-5d20e4"
HEADER = "HEADERVALUE-c4e815"
TOKEN = "TOKEN-2b6f73"
DOMAIN_SECRET = "DOMAINSECRET-0d17ac"
API_KEY = "APIKEY-e53b08"
KEY_STRING = "KEYSTRING-16f7d2"
ACCESS_TOKEN = "ACCESSTOKEN-84ca39"
ID_TOKEN = "IDTOKEN-f2905e"
# What stands alone in its field; the first two are part of a URL.
VALUES = (TOKEN, DOMAIN_SECRET, API_KEY, KEY_STRING, ACCESS_TOKEN, ID_TOKEN)
SECRETS = (PASSWORD, KEY, BEARER, HEADER, *VALUES)

URL = f"https://user:{PASSWORD}@mcp.example.com/mcp?api_key={KEY}"
SHOWN_URL = "https://mcp.example.com/mcp"
HEADERS = {"Authorization": f"Bearer {BEARER}", "X-Api-Key": HEADER}
SHOWN_HEADERS = {"Authorization": REDACTED, "X-Api-Key": REDACTED}

OPENAI_TOOL = {
    "type": "mcp",
    "server_label": "docs",
    "server_description": "The documentation",
    "server_url": URL,
    "authorization": TOKEN,
    "headers": HEADERS,
    "allowed_tools": ["search"],
    "require_approval": "never",
}
OPENAI_STORED = {
    **OPENAI_TOOL,
    "server_url": SHOWN_URL,
    "authorization": REDACTED,
    "headers": SHOWN_HEADERS,
}
INTERACTIONS_TOOL = {
    "type": "mcp_server",
    "name": "docs",
    "url": URL,
    "headers": HEADERS,
    "allowed_tools": [{"mode": "auto", "tools": ["search"]}],
}
INTERACTIONS_STORED = {**INTERACTIONS_TOOL, "url": SHOWN_URL, "headers": SHOWN_HEADERS}
GEMINI_TOOL = {
    "mcp_servers": [
        {
            "name": "docs",
            "streamable_http_transport": {"url": URL, "headers": HEADERS, "timeout": "5s"},
        }
    ]
}
ANTHROPIC_SERVER = {
    "type": "url",
    "url": URL,
    "name": "docs",
    "authorization_token": TOKEN,
    "tool_configuration": {"enabled": True, "allowed_tools": ["search"]},
}
ANTHROPIC_STORED = {**ANTHROPIC_SERVER, "url": SHOWN_URL, "authorization_token": REDACTED}


def _network_policy(secret: str) -> dict[str, Any]:
    return {
        "type": "allowlist",
        "allowed_domains": ["api.example.com"],
        "domain_secrets": [{"domain": "api.example.com", "name": "API_KEY", "value": secret}],
    }


def _code_interpreter(secret: str) -> dict[str, Any]:
    policy = _network_policy(secret)
    return {"type": "code_interpreter", "container": {"type": "auto", "network_policy": policy}}


def _shell(secret: str) -> dict[str, Any]:
    policy = _network_policy(secret)
    return {"type": "shell", "environment": {"type": "container_auto", "network_policy": policy}}


def _search(service: str, key: str) -> dict[str, Any]:
    config = {"api_key": key, "custom_config": {"numResults": 3}}
    return {"type": "retrieval", "retrieval_types": [service], f"{service}_config": config}


GOOGLE_AUTH = {
    "api_key": API_KEY,
    # Its name, and the name of a secret Google keeps, which are no secrets.
    "api_key_config": {
        "name": "key",
        "api_key_string": KEY_STRING,
        "api_key_secret": "projects/p/secrets/s/versions/1",
    },
    "oauth_config": {"access_token": ACCESS_TOKEN, "service_account": "a@p.example.com"},
    "oidc_config": {"id_token": ID_TOKEN},
}
# google-genai 1.64 has no ``api_key`` there.
OLDER_GOOGLE_AUTH = {name: value for name, value in GOOGLE_AUTH.items() if name != "api_key"}
GOOGLE_KEYS = (KEY_STRING, ACCESS_TOKEN, ID_TOKEN)

# Named like the fields of a server's entry, and none of them is one.
FUNCTION_PARAMETERS = {
    "type": "object",
    "properties": {
        "url": {"type": "string", "default": URL},
        "headers": {"type": "object", "default": HEADERS},
        "authorization": {"type": "string", "default": TOKEN},
        "type": {"type": "string", "enum": ["mcp", "url"]},
    },
}

OPENAI_MODEL = "gpt-4o-mini"
CLAUDE_MODEL = "claude-haiku-4-5"
GEMINI_MODEL = "gemini-3.1-flash-lite"


# ----- the providers, at the HTTP boundary -----------------------------------


def _sse(events: list[dict[str, Any]], name: str) -> httpx.Response:
    text = "".join(f"event: {e[name]}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)


class Providers:
    """Answers every endpoint used here, repeating the request's tools in
    the answer where the real one does, and records the requests."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.status = 200
        # What a refusal says, and what an answer that failed does.
        self.error = "MCP server 'docs' failed"
        self.failed = False
        self.fail_mid_stream = False
        # The text of an answer of the Responses API.
        self.says = "hello"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        path = request.url.path
        if request.method == "POST" and not path.endswith("/count_tokens"):
            self.sent.append(body)
        if self.status != 200:
            error = {"message": self.error, "type": "external_connector_error"}
            return httpx.Response(self.status, json={"error": error})
        if path.endswith("/responses"):
            return self._responses(body)
        if path.endswith("/chat/completions"):
            return httpx.Response(200, json=self._chat())
        if path.endswith("/messages"):
            return self._messages(body)
        if "/interactions" in path:
            return self._interactions(body)
        return self._gemini(streamed=path.endswith(":streamGenerateContent"))

    def _responses(self, body: dict[str, Any]) -> httpx.Response:
        text = {"type": "output_text", "text": self.says, "annotations": []}
        whole = {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "model": OPENAI_MODEL,
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "id": "msg_1",
                    "status": "completed",
                    "role": "assistant",
                    "content": [text],
                }
            ],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": body.get("tools", []),
            "usage": {
                "input_tokens": 3,
                "output_tokens": 2,
                "total_tokens": 5,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }
        if self.failed:
            whole["status"] = "failed"
            whole["error"] = {"code": "server_error", "message": self.error}
            listed = {"type": "mcp_list_tools", "id": "l", "server_label": "docs", "tools": []}
            whole["output"] = [{**listed, "error": self.error}]
        if not body.get("stream"):
            return httpx.Response(200, json=whole)
        started = {**whole, "status": "in_progress", "output": [], "usage": None}
        if self.fail_mid_stream:
            failure = {"type": "error", "error": {"message": self.error}}
            created = {"type": "response.created", "sequence_number": 0, "response": started}
            return _sse([created, failure], "type")
        return _sse(
            [
                {"type": "response.created", "sequence_number": 0, "response": started},
                {"type": "response.completed", "sequence_number": 1, "response": whole},
            ],
            "type",
        )

    def _chat(self) -> dict[str, Any]:
        message = {"role": "assistant", "content": "hello"}
        return {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": OPENAI_MODEL,
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

    def _messages(self, body: dict[str, Any]) -> httpx.Response:
        whole = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": CLAUDE_MODEL,
            "content": [{"type": "text", "text": "hello"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 3, "output_tokens": 2},
        }
        if not body.get("stream"):
            return httpx.Response(200, json=whole)
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": "hello"}
        stop = {"stop_reason": "end_turn", "stop_sequence": None}
        return _sse(
            [
                {
                    "type": "message_start",
                    "message": {**whole, "content": [], "stop_reason": None},
                },
                {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": stop, "usage": {"output_tokens": 2}},
                {"type": "message_stop"},
            ],
            "type",
        )

    def _interactions(self, body: dict[str, Any]) -> httpx.Response:
        # The first request's tools: a later ``get`` sends none.
        whole = {
            "id": "int_1",
            "object": "interaction",
            "status": "in_progress" if body.get("background") else "completed",
            "model": GEMINI_MODEL,
            "created": "2026-12-25T10:00:00Z",
            "updated": "2026-12-25T10:00:01Z",
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "hello"}]}],
            "tools": self.sent[0].get("tools", []),
            "usage": {"total_input_tokens": 3, "total_output_tokens": 2, "total_tokens": 5},
        }
        if self.failed:
            whole["status"] = "failed"
            whole["errors"] = [{"code": "internal", "message": self.error}]
        if not body.get("stream"):
            return httpx.Response(200, json=whole)
        bare = {name: value for name, value in whole.items() if name != "steps"}
        text = {"type": "text", "text": "hello"}
        return _sse(
            [
                {
                    "event_type": "interaction.created",
                    "interaction": {**bare, "status": "in_progress"},
                },
                {"event_type": "step.start", "index": 0, "step": {"type": "model_output"}},
                {"event_type": "step.delta", "index": 0, "delta": text},
                {"event_type": "step.stop", "index": 0},
                {"event_type": "interaction.completed", "interaction": bare},
            ],
            "event_type",
        )

    def _gemini(self, *, streamed: bool) -> httpx.Response:
        content = {"role": "model", "parts": [{"text": "hello"}]}
        counts = {"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5}
        whole = {
            "candidates": [{"content": content, "finishReason": "STOP", "index": 0}],
            "usageMetadata": counts,
            "modelVersion": GEMINI_MODEL,
        }
        if not streamed:
            return httpx.Response(200, json=whole)
        text = f"data: {json.dumps(whole)}\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)


# ----- the paths ---------------------------------------------------------------
#
# Each makes one call with the given tools and returns what the caller got.


def _openai(providers: Providers) -> openai.OpenAI:
    http = httpx.Client(transport=httpx.MockTransport(providers))
    return openai.OpenAI(api_key="k", max_retries=0, http_client=http)


def _async_openai(providers: Providers) -> openai.AsyncOpenAI:
    http = httpx.AsyncClient(transport=httpx.MockTransport(providers))
    return openai.AsyncOpenAI(api_key="k", max_retries=0, http_client=http)


def _request(tools: list[Any]) -> dict[str, Any]:
    return {"model": OPENAI_MODEL, "input": "hi", "tools": tools}


def openai_plain(providers: Providers, tools: list[Any]) -> Any:
    return _openai(providers).responses.create(**_request(tools))


def openai_stream(providers: Providers, tools: list[Any]) -> Any:
    return list(_openai(providers).responses.create(**_request(tools), stream=True))[-1].response


def openai_stream_left_early(providers: Providers, tools: list[Any]) -> Any:
    stream = _openai(providers).responses.create(**_request(tools), stream=True)
    first = next(iter(stream))
    stream.close()
    return first.response


def openai_stream_helper(providers: Providers, tools: list[Any]) -> Any:
    with _openai(providers).responses.stream(**_request(tools)) as stream:
        return stream.get_final_response()


def openai_async(providers: Providers, tools: list[Any]) -> Any:
    return asyncio.run(_async_openai(providers).responses.create(**_request(tools)))


def openai_async_stream(providers: Providers, tools: list[Any]) -> Any:
    async def call() -> Any:
        stream = await _async_openai(providers).responses.create(**_request(tools), stream=True)
        return [event async for event in stream][-1].response

    return asyncio.run(call())


def openai_raw_view(providers: Providers, tools: list[Any]) -> Any:
    return _openai(providers).responses.with_raw_response.create(**_request(tools)).parse()


def openai_streaming_view(providers: Providers, tools: list[Any]) -> Any:
    view = _openai(providers).responses.with_streaming_response
    with view.create(**_request(tools)) as response:
        return response.parse()


def openai_generator(providers: Providers, tools: list[Any]) -> Any:
    request = {**_request([]), "tools": (tool for tool in tools)}
    return _openai(providers).responses.create(**request)


def openai_chat(providers: Providers, tools: list[Any]) -> Any:
    """OpenAI's own chat API takes no such tool; servers that speak it do."""
    messages = [{"role": "user", "content": "hi"}]
    client = _openai(providers)
    client.chat.completions.create(model=OPENAI_MODEL, messages=messages, tools=tools)  # type: ignore[call-overload]


def openai_agents_sdk(providers: Providers, tools: list[Any]) -> Any:
    agents = pytest.importorskip("agents")
    from agents.models.openai_responses import OpenAIResponsesModel

    def hosted(tool: dict[str, Any]) -> Any:
        if tool["type"] == "mcp":
            return agents.HostedMCPTool(tool_config=tool)
        if tool["type"] == "code_interpreter":
            return agents.CodeInterpreterTool(tool_config=tool)
        if "environment" not in inspect.signature(agents.ShellTool).parameters:
            pytest.skip("this Agents SDK has no hosted shell")
        return agents.ShellTool(environment=tool["environment"])

    model = OpenAIResponsesModel(model=OPENAI_MODEL, openai_client=_async_openai(providers))
    given = [hosted(tool) for tool in tools]
    agent = agents.Agent(name="a", instructions="Be brief.", model=model, tools=given)
    config = agents.RunConfig(tracing_disabled=True)
    asyncio.run(agents.Runner.run(agent, "hi", run_config=config))


def _litellm_client(providers: Providers) -> Any:
    from litellm.llms.custom_httpx.http_handler import HTTPHandler

    handler = HTTPHandler()
    handler.client = httpx.Client(transport=httpx.MockTransport(providers))
    return handler


def _litellm_async_client(providers: Providers) -> Any:
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    handler = AsyncHTTPHandler()
    handler.client = httpx.AsyncClient(transport=httpx.MockTransport(providers))
    return handler


def _litellm_chat(tools: list[Any]) -> dict[str, Any]:
    messages = [{"role": "user", "content": "hi"}]
    model = f"anthropic/{CLAUDE_MODEL}"
    return {"model": model, "messages": messages, "tools": tools, "api_key": "k"}


def litellm_completion(providers: Providers, tools: list[Any]) -> Any:
    litellm.completion(**_litellm_chat(tools), client=_litellm_client(providers))


def litellm_stream(providers: Providers, tools: list[Any]) -> Any:
    client = _litellm_client(providers)
    list(litellm.completion(**_litellm_chat(tools), stream=True, client=client))


def litellm_acompletion(providers: Providers, tools: list[Any]) -> Any:
    client = _litellm_async_client(providers)
    asyncio.run(litellm.acompletion(**_litellm_chat(tools), client=client))


def _litellm_responses(tools: list[Any], model: str) -> dict[str, Any]:
    return {"model": model, "input": "hi", "tools": tools, "api_key": "k"}


def litellm_responses(providers: Providers, tools: list[Any]) -> Any:
    request = _litellm_responses(tools, OPENAI_MODEL)
    return litellm.responses(**request, client=_litellm_client(providers))


def litellm_responses_stream(providers: Providers, tools: list[Any]) -> Any:
    request = _litellm_responses(tools, OPENAI_MODEL)
    return list(litellm.responses(**request, stream=True, client=_litellm_client(providers)))


def litellm_aresponses(providers: Providers, tools: list[Any]) -> Any:
    request = _litellm_responses(tools, OPENAI_MODEL)
    client = _litellm_async_client(providers)
    return asyncio.run(litellm.aresponses(**request, client=client))


def litellm_gemini(providers: Providers, tools: list[Any]) -> Any:
    request = {**_litellm_chat(tools), "model": f"gemini/{GEMINI_MODEL}"}
    litellm.completion(**request, client=_litellm_client(providers))


def litellm_responses_bridged(providers: Providers, tools: list[Any]) -> Any:
    """litellm asks Anthropic and builds the Responses answer itself."""
    request = _litellm_responses(tools, f"anthropic/{CLAUDE_MODEL}")
    return litellm.responses(**request, client=_litellm_client(providers))


def _genai(providers: Providers, *, vertex: bool = False) -> Any:
    from google import genai
    from google.oauth2.credentials import Credentials

    transport = httpx.MockTransport(providers)
    options = genai_types.HttpOptions(
        httpx_client=httpx.Client(transport=transport),
        httpx_async_client=httpx.AsyncClient(transport=transport),
    )
    if vertex:
        return genai.Client(
            vertexai=True,
            project="p",
            location="us-central1",
            credentials=Credentials("t"),  # type: ignore[no-untyped-call]
            http_options=options,
        )
    return genai.Client(api_key="k", http_options=options)


def _interaction(tools: list[Any]) -> dict[str, Any]:
    return {"model": GEMINI_MODEL, "input": "hi", "tools": tools}


def interactions_plain(providers: Providers, tools: list[Any]) -> Any:
    return _genai(providers).interactions.create(**_interaction(tools))


def interactions_stream(providers: Providers, tools: list[Any]) -> Any:
    list(_genai(providers).interactions.create(**_interaction(tools), stream=True))


def interactions_async(providers: Providers, tools: list[Any]) -> Any:
    return asyncio.run(_genai(providers).aio.interactions.create(**_interaction(tools)))


def interactions_raw_view(providers: Providers, tools: list[Any]) -> Any:
    view = _genai(providers).interactions.with_raw_response
    return view.create(**_interaction(tools)).parse()


def interactions_background(providers: Providers, tools: list[Any]) -> Any:
    client = _genai(providers)
    run = client.interactions.create(**_interaction(tools), background=True)
    return client.interactions.get(run.id)


def _generate(tools: list[Any]) -> dict[str, Any]:
    return {"model": GEMINI_MODEL, "contents": "hi", "config": {"tools": tools}}


def gemini_plain(providers: Providers, tools: list[Any]) -> Any:
    _genai(providers).models.generate_content(**_generate(tools))


def gemini_stream(providers: Providers, tools: list[Any]) -> Any:
    list(_genai(providers).models.generate_content_stream(**_generate(tools)))


def gemini_async(providers: Providers, tools: list[Any]) -> Any:
    asyncio.run(_genai(providers).aio.models.generate_content(**_generate(tools)))


# The tools below exist on Vertex AI only.


def vertex_plain(providers: Providers, tools: list[Any]) -> Any:
    _genai(providers, vertex=True).models.generate_content(**_generate(tools))


def vertex_stream(providers: Providers, tools: list[Any]) -> Any:
    client = _genai(providers, vertex=True)
    list(client.models.generate_content_stream(**_generate(tools)))


def vertex_async(providers: Providers, tools: list[Any]) -> Any:
    client = _genai(providers, vertex=True)
    asyncio.run(client.aio.models.generate_content(**_generate(tools)))


def _as_tools(body: dict[str, Any]) -> Any:
    return body["tools"]


def _as_mcp_servers(body: dict[str, Any]) -> Any:
    return body["mcp_servers"]


IN_URL_AND_HEADERS = (PASSWORD, KEY, BEARER, HEADER)
MCP_VALUES = (*IN_URL_AND_HEADERS, TOKEN)


class Path(NamedTuple):
    call: Callable[[Providers, list[Any]], Any]
    tool: dict[str, Any]
    # What is stored of it when the answer's own ``tools`` repeat it, too.
    repeated: dict[str, Any] | None = None
    # What the provider received of the tool, and the values in it.
    received: Callable[[dict[str, Any]], Any] = _as_tools
    values: tuple[str, ...] = MCP_VALUES


OPENAI_PATHS = {
    call.__name__: Path(call, OPENAI_TOOL, OPENAI_STORED)
    for call in (
        openai_plain,
        openai_stream,
        openai_stream_left_early,
        openai_stream_helper,
        openai_async,
        openai_async_stream,
        openai_raw_view,
        openai_streaming_view,
        openai_generator,
    )
}
OPENAI_PATHS["openai_chat"] = Path(openai_chat, OPENAI_TOOL)
OPENAI_PATHS["openai_agents_sdk"] = Path(openai_agents_sdk, OPENAI_TOOL, OPENAI_STORED)
for _call in (
    openai_plain,
    openai_stream,
    openai_stream_left_early,
    openai_stream_helper,
    openai_async,
    openai_async_stream,
    openai_raw_view,
    openai_streaming_view,
    openai_generator,
    openai_agents_sdk,
):
    for _tool in (_code_interpreter, _shell):
        OPENAI_PATHS[f"{_call.__name__}{_tool.__name__}"] = Path(
            _call, _tool(DOMAIN_SECRET), _tool(REDACTED), values=(DOMAIN_SECRET,)
        )
LITELLM_PATHS = {
    # litellm hands Anthropic the bearer token of an ``mcp`` tool, and no
    # other header.
    "litellm_completion with OpenAI's tool": Path(
        litellm_completion, OPENAI_TOOL, None, _as_mcp_servers, (PASSWORD, KEY, BEARER)
    ),
    **{
        call.__name__: Path(call, ANTHROPIC_SERVER, None, _as_mcp_servers, (PASSWORD, KEY, TOKEN))
        for call in (litellm_completion, litellm_stream, litellm_acompletion)
    },
    "litellm_gemini_google_maps": Path(
        litellm_gemini,
        {"googleMaps": {"authConfig": {"apiKey": API_KEY}, "enableWidget": True}},
        values=(API_KEY,),
    ),
}
LITELLM_RESPONSES_PATHS = {
    **{
        call.__name__: Path(call, OPENAI_TOOL, OPENAI_STORED)
        for call in (litellm_responses, litellm_responses_stream, litellm_aresponses)
    },
    **{
        f"{call.__name__}{tool.__name__}": Path(
            call, tool(DOMAIN_SECRET), tool(REDACTED), values=(DOMAIN_SECRET,)
        )
        for call in (litellm_responses, litellm_responses_stream, litellm_aresponses)
        for tool in (_code_interpreter, _shell)
    },
    "litellm_responses_bridged": Path(
        litellm_responses_bridged,
        OPENAI_TOOL,
        OPENAI_STORED,
        _as_mcp_servers,
        (PASSWORD, KEY, BEARER),
    ),
}
INTERACTIONS_PATHS = {
    call.__name__: Path(call, INTERACTIONS_TOOL, INTERACTIONS_STORED, values=IN_URL_AND_HEADERS)
    for call in (
        interactions_plain,
        interactions_stream,
        interactions_async,
        interactions_raw_view,
        interactions_background,
    )
}
INTERACTIONS_PATHS |= {
    f"{call.__name__}_{service}": Path(
        call, _search(service, API_KEY), _search(service, REDACTED), values=(API_KEY,)
    )
    for call in (
        interactions_plain,
        interactions_stream,
        interactions_async,
        interactions_raw_view,
        interactions_background,
    )
    for service in ("exa_ai_search", "parallel_ai_search")
}
VERTEX_CALLS = (vertex_plain, vertex_stream, vertex_async)
VERTEX_SEARCH_PATHS = {
    f"{call.__name__}_{service}": Path(
        call,
        {service: {"api_key": API_KEY, "custom_configs": {"numResults": 3}}},
        values=(API_KEY,),
    )
    for call in VERTEX_CALLS
    for service in ("exa_ai_search", "parallel_ai_search")
}
VERTEX_API_KEY_PATHS = {
    f"{call.__name__}_google_maps_api_key": Path(
        call, {"google_maps": {"auth_config": {"api_key": API_KEY}}}, values=(API_KEY,)
    )
    for call in VERTEX_CALLS
}
VERTEX_PATHS = {
    **{
        f"{call.__name__}_google_maps": Path(
            call, {"google_maps": {"auth_config": OLDER_GOOGLE_AUTH}}, values=GOOGLE_KEYS
        )
        for call in VERTEX_CALLS
    },
    **{
        f"{call.__name__}_external_api": Path(
            call,
            {
                "retrieval": {
                    "external_api": {
                        "api_spec": "ELASTIC_SEARCH",
                        "endpoint": URL,
                        "auth_config": OLDER_GOOGLE_AUTH,
                        "api_auth": {"api_key_config": {"api_key_string": KEY_STRING}},
                        "elastic_search_params": {"index": "i"},
                    }
                }
            },
            values=(PASSWORD, KEY, *GOOGLE_KEYS),
        )
        for call in VERTEX_CALLS
    },
}
GEMINI_PATHS = {
    call.__name__: Path(call, GEMINI_TOOL, values=IN_URL_AND_HEADERS)
    for call in (gemini_plain, gemini_stream, gemini_async)
}


def _litellm_responses_marks() -> list[pytest.MarkDecorator]:
    if litellm is None:
        return [pytest.mark.skip(reason="litellm is not installed")]
    from .test_interceptor_litellm import requires_litellm_responses

    return [requires_litellm_responses]


def _params() -> list[Any]:
    groups: list[tuple[dict[str, Path], list[pytest.MarkDecorator]]] = [
        (OPENAI_PATHS, []),
        (LITELLM_PATHS, [pytest.mark.skipif(litellm is None, reason="litellm is not installed")]),
        (LITELLM_RESPONSES_PATHS, _litellm_responses_marks()),
        (
            INTERACTIONS_PATHS,
            [pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here")],
        ),
        (
            GEMINI_PATHS,
            [pytest.mark.skipif(not HAS_GENAI_SERVERS, reason="google-genai has no McpServer")],
        ),
        (VERTEX_PATHS, [pytest.mark.skipif(not HAS_GENAI, reason="no google-genai here")]),
        (
            VERTEX_API_KEY_PATHS,
            [pytest.mark.skipif(not HAS_MAPS_API_KEY, reason="no api_key in AuthConfig here")],
        ),
        (
            VERTEX_SEARCH_PATHS,
            [pytest.mark.skipif(not HAS_EXA, reason="google-genai has no Exa search")],
        ),
    ]
    return [
        pytest.param(path, id=name, marks=marks)
        for paths, marks in groups
        for name, path in paths.items()
    ]


every_path = pytest.mark.parametrize("path", _params())


@pytest.fixture
def providers() -> Providers:
    return Providers()


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bool], Session]]:
    """Starts a session with every SDK used here patched."""
    undo: list[Callable[[], None]] = []

    def begin(capture: bool) -> Session:
        session = _session(capture=capture)
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
        patch_openai_classes(quiet=True)
        patch_anthropic_classes(quiet=True)
        undo.extend([unpatch_openai_classes, unpatch_anthropic_classes])
        if litellm is not None:
            from flightdeck_sensor.interceptor import litellm as litellm_interceptor

            litellm_interceptor.patch_litellm_functions(quiet=True)
            undo.append(litellm_interceptor.unpatch_litellm_functions)
        if HAS_GENAI:
            from flightdeck_sensor.interceptor import google_genai, google_interactions

            google_genai.patch_google_genai(quiet=True)
            google_interactions.patch_google_interactions(quiet=True)
            undo.append(google_genai.unpatch_google_genai)
            undo.append(google_interactions.unpatch_google_interactions)
        return session

    yield begin
    for unpatch in undo:
        unpatch()


def _post_call(session: Session) -> dict[str, Any]:
    (event,) = [e for e in _events(session) if e["event_type"] == "post_call"]
    return event


def _wire(session: Session) -> str:
    """Every event as JSON. An object JSON cannot write fails the test."""
    return json.dumps(_events(session))


def _shown(sent: Any) -> str:
    """The JSON of ``sent`` with the credentials written as they are stored,
    and not one other character changed."""
    text = json.dumps(sent).replace(URL, SHOWN_URL)
    for value in (HEADERS["Authorization"], HEADER, *VALUES):
        text = text.replace(value, REDACTED)
    return text


def _without_nulls(value: Any) -> Any:
    """The SDK's dump of an answer adds the fields the provider left out."""
    if isinstance(value, dict):
        return {name: _without_nulls(item) for name, item in value.items() if item is not None}
    return [_without_nulls(item) for item in value] if isinstance(value, list) else value


def _assert_no_secret(text: str) -> None:
    assert [secret for secret in SECRETS if secret in text] == []


# ----- every path ----------------------------------------------------------------


@every_path
def test_the_credentials_reach_the_provider_and_no_event(
    path: Path, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    tools = [copy.deepcopy(path.tool)]

    path.call(providers, tools)

    received = json.dumps(path.received(providers.sent[0]))
    assert [value for value in path.values if value not in received] == []
    assert tools == [path.tool], "the caller's own tools were changed"
    _assert_no_secret(_wire(session))
    event = _post_call(session)
    assert event["has_content"] is True
    # litellm stores what its caller gave it, whatever it makes of that.
    sent = providers.sent[0]["tools"] if path.received is _as_tools else tools
    assert json.dumps(event["content"]["tools"]) == _shown(sent)


@every_path
def test_with_capture_off_nothing_of_the_tools_is_sent(
    path: Path, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(False)

    path.call(providers, [copy.deepcopy(path.tool)])

    wire = _wire(session)
    _assert_no_secret(wire)
    assert REDACTED not in wire
    assert "example.com" not in wire
    event = _post_call(session)
    assert not event.get("has_content")
    assert event.get("content") is None


@pytest.mark.parametrize("path", [p for p in _params() if p.values[0].repeated])
def test_the_tools_a_provider_repeats_in_its_answer_are_covered(
    path: Path, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)

    answer = path.call(providers, [copy.deepcopy(path.tool)])

    if path.call is litellm_responses_bridged and not answer.tools:
        pytest.skip("this litellm repeats no tools in the answer it builds itself")
    assert path.repeated is not None
    (stored,) = _post_call(session)["content"]["response"]["tools"]
    assert _without_nulls(stored) == path.repeated


def test_the_answer_the_caller_gets_is_the_providers(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    start(True)
    response = openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])
    (tool,) = response.tools
    assert (tool.server_url, tool.authorization, tool.headers) == (URL, TOKEN, HEADERS)


def test_a_response_that_is_a_plain_dict_is_not_changed() -> None:
    """Such a response is stored as it is, so it is the caller's object."""
    response = {"id": "r", "tools": [copy.deepcopy(OPENAI_TOOL)]}
    before = copy.deepcopy(response)
    stored = without_tool_credentials({"tools": None, "input": None, "response": response})
    assert response == before
    assert stored["response"] == {"id": "r", "tools": [OPENAI_STORED]}


def test_anthropics_own_argument_is_not_stored_at_all(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    import anthropic

    session = start(True)
    client = anthropic.Anthropic(
        api_key="k",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(providers)),
    )
    toolset = {"type": "mcp_toolset", "mcp_server_name": "docs"}
    client.beta.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=10,
        messages=[{"role": "user", "content": "hi"}],
        mcp_servers=[ANTHROPIC_SERVER],  # type: ignore[list-item]
        tools=[toolset],  # type: ignore[list-item]
    )
    assert TOKEN in json.dumps(providers.sent[-1]["mcp_servers"])
    _assert_no_secret(_wire(session))
    assert _post_call(session)["content"]["tools"] == [toolset]


@pytest.mark.parametrize("capture", [True, False], ids=["capture on", "capture off"])
def test_a_refused_call_reports_none_of_them(
    capture: bool, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(capture)
    providers.status = 424
    with pytest.raises(openai.APIStatusError):
        openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])
    assert "llm_error" in [e["event_type"] for e in _events(session)]
    _assert_no_secret(_wire(session))


def test_when_they_cannot_be_taken_out_the_call_is_reported_without_content(
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(url: str, *_: Any) -> str:
        raise ValueError(url)

    monkeypatch.setattr(tool_credentials, "shown_form", broken)
    session = start(True)
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        response = openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])

    assert response.output_text == "hello"
    event = _post_call(session)
    assert (event["tokens_input"], event["tokens_output"]) == (3, 2)
    assert not event.get("has_content")
    assert event.get("content") is None
    _assert_no_secret(_wire(session))
    _assert_no_secret(caplog.text)
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "reported without its content (ValueError at " in warning.getMessage()


# ----- a provider that quotes the request in an error ---------------------------


def _error_text(session: Session) -> str:
    (event,) = [e for e in _events(session) if e["event_type"] == "llm_error"]
    text = event["error"]["error_message"]
    assert isinstance(text, str)
    return text


@every_path
def test_a_refusal_that_quotes_the_values_is_stored_without_them(
    path: Path, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    providers.status = 400
    providers.error = " ".join(path.values)
    with pytest.raises(Exception, match="."):
        path.call(providers, [copy.deepcopy(path.tool)])
    _assert_no_secret(_wire(session))
    assert REDACTED in _error_text(session)


@pytest.mark.parametrize(
    ("said", "stored"),
    [
        (f"Invalid value: '{URL}'", f"Invalid value: '{SHOWN_URL}'"),
        # Only a part of the URL.
        (f"no route to https://user:{PASSWORD}@mcp.example.com", None),
        (f"wrong password {PASSWORD} for user", f"wrong password {REDACTED} for user"),
        (f"no such key: {KEY}.", f"no such key: {REDACTED}."),
        (f"got header {HEADERS['Authorization']}", f"got header {REDACTED}"),
        # Without the word before it.
        (f"token {BEARER} has expired", f"token {REDACTED} has expired"),
        (f"{HEADER} and {TOKEN}, twice {TOKEN}", f"{REDACTED} and {REDACTED}, twice {REDACTED}"),
        ("Unknown server 'docs'", "Unknown server 'docs'"),
    ],
)
def test_what_is_stored_of_an_error_that_quotes_a_value(
    said: str, stored: str | None, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    providers.status = 400
    providers.error = said
    with pytest.raises(openai.APIStatusError) as raised:
        openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])
    assert said in raised.value.message, "the caller's exception is the provider's"
    _assert_no_secret(_wire(session))
    expected = stored or f"no route to https://{REDACTED}@mcp.example.com"
    assert expected in _error_text(session)


# A key as the user name, in the query and in the fragment, each without a name.
BARE_URL = f"https://{TOKEN}:x@mcp.example.com/mcp?a=1&{KEY}#{BEARER}"
# What a base64 key can hold, and an apostrophe.
ODD_KEY = f"{HEADER}+/{API_KEY}=="
APOSTROPHE = f"{HEADER}'{API_KEY}"


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        pytest.param({"server_url": BARE_URL}, f"no user {TOKEN}", id="user name"),
        pytest.param(
            {"server_url": BARE_URL},
            f"no route to https://{TOKEN}:***@mcp.example.com",
            id="user name beside a masked password",
        ),
        pytest.param({"server_url": BARE_URL}, f"unknown {KEY}", id="part of the query"),
        pytest.param({"server_url": BARE_URL}, f"no section {BEARER}", id="fragment"),
        pytest.param({"server_url": BARE_URL}, f"near {BEARER[:-2]}...", id="piece of a fragment"),
        pytest.param(
            {"server_url": f"https://mcp.example.com/mcp?a=1&{KEY}=="},
            f"bad {KEY}==",
            id="padded key",
        ),
        # Between double quotes, so that the SDK's own error, which shows the
        # answer as a Python dict, has to escape the apostrophe.
        pytest.param({"authorization": APOSTROPHE}, f'got "{APOSTROPHE}"', id="apostrophe"),
        pytest.param(
            {"authorization": ODD_KEY}, f"got {quote(ODD_KEY, safe='')}", id="URL-encoded"
        ),
        pytest.param({"authorization": ODD_KEY}, f"got {quote(ODD_KEY)}", id="its slash kept"),
        pytest.param(
            {"headers": {"Authorization": f"Bearer {ODD_KEY}"}},
            f"got {quote(ODD_KEY, safe='')}",
            id="URL-encoded, without the word before it",
        ),
        pytest.param(
            {"server_url": BARE_URL},
            f"no route to https://proxy.example.com/?to={quote(BARE_URL, safe='')}",
            id="URL-encoded URL",
        ),
        pytest.param(
            {"server_url": URL}, f"no route to /?to={quote(URL, safe='')}", id="another one"
        ),
    ],
)
def test_the_forms_an_error_can_quote_a_value_in(
    fields: dict[str, Any], said: str, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    providers.status = 400
    providers.error = said
    tool = {"type": "mcp", "server_label": "docs", "require_approval": "never", **fields}
    with pytest.raises(openai.APIStatusError):
        openai_plain(providers, [tool])
    text = _error_text(session)
    _assert_no_secret(_wire(session))
    assert _pieces_in(text) == []
    assert said.split()[0] in text, "the provider's own words stay"


ITEMS: list[dict[str, Any]] = [
    {"type": "additional_tools", "role": "developer", "tools": [OPENAI_TOOL]},
    {"type": "tool_search_output", "call_id": "c", "status": "completed", "tools": [OPENAI_TOOL]},
    {
        "type": "system_input",
        "added_tools": [INTERACTIONS_TOOL],
        "removed_tools": [INTERACTIONS_TOOL],
    },
]
STORED_ITEMS: list[dict[str, Any]] = [
    {**ITEMS[0], "tools": [OPENAI_STORED]},
    {**ITEMS[1], "tools": [OPENAI_STORED]},
    {**ITEMS[2], "added_tools": [INTERACTIONS_STORED], "removed_tools": [INTERACTIONS_STORED]},
]


# ----- the shapes a caller can give them in -----------------------------------
#
# Either the credentials in it are found, or the event goes without the text
# that could quote them. ``FOUND``: the text is stored without them. ``NO_TEXT``:
# the exception's class name alone.

FOUND, NO_TEXT = "found", "no text"


@dataclasses.dataclass
class _Server:
    """A type of the caller's own, whose repr shows what it holds."""

    type: str
    url: str
    name: str
    authorization_token: str


SERVER = {"type": "url", "url": SHOWN_URL, "name": "docs", "authorization_token": TOKEN}
# shape of ``mcp_servers`` -> how it is made, and what is stored
SERVER_SHAPES: dict[str, tuple[Callable[[], Any], str]] = {
    "list": (lambda: [SERVER], FOUND),
    "tuple": (lambda: (SERVER,), FOUND),
    "deque": (lambda: collections.deque([SERVER]), FOUND),
    "values of a dict": (lambda: {"a": SERVER}.values(), FOUND),
    "generator": (lambda: (server for server in [SERVER]), NO_TEXT),
    "map": (lambda: map(dict, [SERVER]), NO_TEXT),
    "iterator of a list": (lambda: iter([SERVER]), NO_TEXT),
    "entry that is a mapping and no dict": (lambda: [types.MappingProxyType(SERVER)], FOUND),
    "entry of a type of the caller's": (lambda: [_Server(**SERVER)], NO_TEXT),
}


def _ask_claude(providers: Providers, servers: Any, *, stream: bool = False) -> None:
    import anthropic

    http = httpx.Client(transport=httpx.MockTransport(providers))
    client = anthropic.Anthropic(api_key="k", max_retries=0, http_client=http)
    client.beta.messages.create(**_claude_request(servers), stream=stream)


def _ask_claude_streaming(providers: Providers, servers: Any) -> None:
    _ask_claude(providers, servers, stream=True)


def _ask_claude_stream_helper(providers: Providers, servers: Any) -> None:
    import anthropic

    http = httpx.Client(transport=httpx.MockTransport(providers))
    client = anthropic.Anthropic(api_key="k", max_retries=0, http_client=http)
    with client.beta.messages.stream(**_claude_request(servers)) as stream:
        stream.until_done()


def _ask_claude_async(providers: Providers, servers: Any) -> None:
    import anthropic

    http = httpx.AsyncClient(transport=httpx.MockTransport(providers))
    client = anthropic.AsyncAnthropic(api_key="k", max_retries=0, http_client=http)
    asyncio.run(client.beta.messages.create(**_claude_request(servers)))  # type: ignore[call-overload]


def _claude_request(servers: Any) -> dict[str, Any]:
    question = [{"role": "user", "content": "hi"}]
    request = {"model": CLAUDE_MODEL, "max_tokens": 10, "messages": question}
    return {**request, "mcp_servers": servers}


@pytest.mark.parametrize(
    "ask", [_ask_claude, _ask_claude_async, _ask_claude_streaming, _ask_claude_stream_helper]
)
@pytest.mark.parametrize("shape", SERVER_SHAPES)
def test_a_refusal_that_quotes_servers_given_in_any_shape(
    shape: str,
    ask: Callable[[Providers, Any], None],
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    make, outcome = SERVER_SHAPES[shape]
    session = start(True)
    providers.status = 400
    providers.error = f"mcp_servers.0: {TOKEN} is not valid"

    with pytest.raises(Exception, match=".") as raised:
        ask(providers, make())

    if providers.sent:
        # Nothing the SDK had to read was taken from it.
        assert providers.sent[0]["mcp_servers"] == [SERVER]
        assert TOKEN in str(raised.value)
    else:
        # The SDK refused it itself: only a type of the caller's own.
        assert shape == "entry of a type of the caller's"
    _assert_no_secret(_wire(session))
    text = _error_text(session)
    if outcome == FOUND:
        assert f"mcp_servers.0: {REDACTED} is not valid" in text
    else:
        assert text == type(raised.value).__name__


@pytest.mark.parametrize(
    ("call", "tool"),
    [
        *[(call, OPENAI_TOOL) for call in (openai_plain, openai_stream, openai_async)],
        *[(call, OPENAI_TOOL) for call in (openai_raw_view, openai_stream_helper, openai_chat)],
        pytest.param(
            interactions_plain,
            INTERACTIONS_TOOL,
            marks=pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here"),
        ),
        pytest.param(
            interactions_async,
            INTERACTIONS_TOOL,
            marks=pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here"),
        ),
        pytest.param(
            litellm_completion,
            ANTHROPIC_SERVER,
            marks=pytest.mark.skipif(litellm is None, reason="litellm is not installed"),
        ),
    ],
)
def test_a_refusal_that_quotes_tools_given_as_a_generator(
    call: Callable[[Providers, Any], Any],
    tool: dict[str, Any],
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    """The sensor reads this argument itself, and hands the SDK the same."""
    session = start(True)
    providers.status = 400
    given = [secret for secret in SECRETS if secret in json.dumps(tool)]
    providers.error = " ".join(given)
    with pytest.raises(Exception, match="."):
        call(providers, (each for each in [copy.deepcopy(tool)]))
    _assert_no_secret(_wire(session))
    if providers.sent:
        assert _error_text(session).count(REDACTED) == len(given)


def _tool(**fields: Any) -> dict[str, Any]:
    return {"type": "mcp", "server_label": "docs", "server_url": SHOWN_URL, **fields}


# A second value under a name a plain dict holds once.
SECOND = f"second-{KEY}"
TWICE = [("X-Key", HEADER), ("X-Key", SECOND)]


class _Headers(collections.UserDict):  # type: ignore[type-arg]
    """A mapping whose ``items`` has one name twice, as a multidict's does."""

    def items(self) -> Any:
        return collections.deque(TWICE)


in_any_shape = pytest.mark.parametrize(
    ("arguments", "secret", "outcome"),
    [
        pytest.param({"tools": [_tool(headers=headers)]}, secret, outcome, id=f"headers: {name}")
        for name, headers, secret, outcome in [
            ("pairs", TWICE, SECOND, FOUND),
            ("items of a dict", {"X-Key": HEADER}.items(), HEADER, FOUND),
            ("a mapping", types.MappingProxyType({"X-Key": HEADER}), HEADER, FOUND),
            ("httpx's", httpx.Headers({"X-Key": HEADER}), HEADER, FOUND),
            ("one name twice", _Headers({"X-Key": HEADER}), SECOND, FOUND),
            ("a tuple for a value", {"X-Key": (HEADER,)}, HEADER, FOUND),
            ("text", f"X-Key: {HEADER}", HEADER, FOUND),
            ("iterator", iter(TWICE), HEADER, NO_TEXT),
        ]
    ]
    + [
        pytest.param({"tools": [_tool(authorization=token)]}, TOKEN, outcome, id=f"token: {name}")
        for name, token, outcome in [
            ("bytes", TOKEN.encode(), FOUND),
            ("bytes that are no text", b"\xff" + TOKEN.encode(), NO_TEXT),
            ("pydantic's secret", pydantic.SecretStr(TOKEN), NO_TEXT),
        ]
    ]
    + [
        pytest.param(arguments, secret, outcome, id=name)
        for name, arguments, secret, outcome in [
            ("token: number", {"tools": [_tool(authorization=9876543210)]}, "9876543210", FOUND),
            ("type misspelled", {"tools": [{**OPENAI_TOOL, "type": "MCP"}]}, TOKEN, FOUND),
            ("type left out", {"tools": [{"authorization": TOKEN}]}, TOKEN, FOUND),
            ("URL in a server's place", {"mcp_servers": [URL]}, PASSWORD, FOUND),
            ("JSON in the servers' place", {"mcp_servers": json.dumps([SERVER])}, TOKEN, NO_TEXT),
            ("JSON in a tool's place", {"tools": [json.dumps(OPENAI_TOOL)]}, TOKEN, NO_TEXT),
            (
                "extra_body: a mapping",
                {"extra_body": types.MappingProxyType({"tools": [OPENAI_TOOL]})},
                TOKEN,
                FOUND,
            ),
            (
                "extra_body: iterator",
                {"extra_body": {"tools": iter([OPENAI_TOOL])}},
                TOKEN,
                NO_TEXT,
            ),
            (
                "request: iterator",
                {"request": {"body": {"tools": iter([INTERACTIONS_TOOL])}}},
                HEADER,
                NO_TEXT,
            ),
            ("config: iterator", {"config": {"tools": iter([GEMINI_TOOL])}}, HEADER, NO_TEXT),
            ("input: a mapping", {"input": [types.MappingProxyType(ITEMS[0])]}, TOKEN, FOUND),
            ("input: iterator in an item", {"input": [{"tools": iter([1])}]}, TOKEN, NO_TEXT),
        ]
    ],
)


@in_any_shape
def test_an_error_that_quotes_arguments_of_any_shape(
    arguments: dict[str, Any], secret: str, outcome: str, start: Callable[[bool], Session]
) -> None:
    """The text as it is stored, for arguments no SDK takes too: one can still
    show them in its own error."""
    kwargs = base._sending(start(True), arguments)
    text = base._storable_text(ValueError(f"cannot use {secret} here"), kwargs)
    assert text == ("" if outcome == NO_TEXT else f"cannot use {REDACTED} here")


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"tools": [len, _Server, openai.NOT_GIVEN]}, id="functions"),
        pytest.param({"tools": openai.NOT_GIVEN, "mcp_servers": None}, id="left out"),
        pytest.param({"input": "[why] {not}?"}, id="a prompt"),
        pytest.param({"input": ["a", b"b", 1, 2.5, None]}, id="texts and numbers"),
        pytest.param({"input": [{"role": "user", "content": iter(["x"])}]}, id="a message"),
        pytest.param({"tools": [{"type": "shell", "environment": "env_1"}]}, id="an id"),
        pytest.param({"environment": {"network": "expired"}}, id="a network's setting"),
        pytest.param({"environment": {"network": {"allowlist": "expired"}}}, id="an allowlist's"),
        pytest.param({"tools": [{"name": "f", "parameters": iter([])}]}, id="parameters"),
        pytest.param({"metadata": iter([]), "extra_body": {"other": iter([])}}, id="elsewhere"),
    ],
)
def test_what_holds_no_credential_costs_no_text(
    arguments: dict[str, Any], start: Callable[[bool], Session]
) -> None:
    """A function, an argument left out, a prompt, an id, and what stands
    where none is looked for."""
    said = "environment env_1 has expired"
    kwargs = base._sending(start(True), arguments)
    assert base._storable_text(ValueError(said), kwargs) == said


def test_an_iterator_that_fails_while_the_sensor_reads_it(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    """What it would have given next is not known."""

    def tools() -> Iterator[dict[str, Any]]:
        yield _tool()
        raise RuntimeError(f"cannot make {OPENAI_TOOL}")

    session = start(True)
    with pytest.raises(RuntimeError):
        openai_plain(providers, tools())  # type: ignore[arg-type]
    _assert_no_secret(_wire(session))
    assert _error_text(session) == "RuntimeError"


@pytest.mark.parametrize("nested", [False, True], ids=["alone", "in a list"])
def test_an_input_that_gives_numbers_and_then_fails(
    nested: bool, providers: Providers, start: Callable[[bool], Session]
) -> None:
    """Token ids are not looked at one by one, but that it failed counts."""

    def ids() -> Iterator[int]:
        yield from (1, 2, 3)
        raise RuntimeError(f"cannot make {OPENAI_TOOL}")

    session = start(True)
    given: Any = [ids()] if nested else ids()
    with pytest.raises(RuntimeError):
        _openai(providers).embeddings.create(model="text-embedding-3-small", input=given)
    _assert_no_secret(_wire(session))
    assert _error_text(session) == "RuntimeError"


def test_what_the_caller_took_out_after_the_call_is_still_looked_for(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    providers.fail_mid_stream = True
    providers.error = f"lost {TOKEN}"
    body = {"tools": [copy.deepcopy(OPENAI_TOOL)]}
    stream = _openai(providers).responses.create(
        model=OPENAI_MODEL, input="hi", stream=True, extra_body=body
    )
    body.clear()
    with pytest.raises(openai.APIError):
        list(stream)
    _assert_no_secret(_wire(session))
    assert f"lost {REDACTED}" in _error_text(session)


class _FilledIn(dict):  # type: ignore[type-arg]
    """A dict that gives its values when it is read, with the token filled in,
    as a configuration that reads the environment does."""

    def __getitem__(self, key: str) -> Any:
        value = super().__getitem__(key)
        return value.replace("%(token)s", TOKEN) if isinstance(value, str) else value

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self else default  # noqa: SIM401 (that is ``get``)

    def items(self) -> Any:
        return [(key, self[key]) for key in self]

    def values(self) -> Any:
        return [self[key] for key in self]


@pytest.mark.parametrize("ask", [_ask_claude, _ask_claude_async, openai_plain, openai_stream])
def test_a_dict_that_gives_its_values_when_it_is_read(
    ask: Callable[[Providers, Any], Any],
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    """What it holds inside is not what the SDK sends."""
    session = start(True)
    providers.status = 400
    providers.error = f"{TOKEN} is not valid"
    entry = SERVER if ask in (_ask_claude, _ask_claude_async) else _tool(authorization="")
    field = "authorization_token" if entry is SERVER else "authorization"
    with pytest.raises(Exception, match="."):
        ask(providers, [_FilledIn({**entry, field: "%(token)s"})])
    assert TOKEN in json.dumps(providers.sent[0]), "the provider got the token"
    _assert_no_secret(_wire(session))
    assert f"{REDACTED} is not valid" in _error_text(session)


# A server's fields under names in other capitals, and what is stored of them.
OTHER_CAPITALS: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({"Authorization": TOKEN}, {"Authorization": REDACTED}),
    ({"AUTHORIZATION_TOKEN": TOKEN}, {"AUTHORIZATION_TOKEN": REDACTED}),
    ({"authorizationToken": TOKEN}, {"authorizationToken": REDACTED}),
    ({"Authorization-Token": TOKEN}, {"Authorization-Token": REDACTED}),
    ({"Headers": {"X-Key": TOKEN}}, {"Headers": {"X-Key": REDACTED}}),
    ({"serverURL": f"{SHOWN_URL}?k={TOKEN}"}, {"serverURL": SHOWN_URL}),
]
OTHER_CAPITALS_IDS = [next(iter(fields)) for fields, _ in OTHER_CAPITALS]


@pytest.mark.parametrize(("fields", "kept"), OTHER_CAPITALS, ids=OTHER_CAPITALS_IDS)
@pytest.mark.parametrize("call", [openai_plain, litellm_completion])
def test_a_credential_under_its_name_in_other_capitals_is_not_in_the_content(
    call: Callable[[Providers, list[Any]], Any],
    fields: dict[str, Any],
    kept: dict[str, Any],
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    if call is litellm_completion and litellm is None:
        pytest.skip("litellm is not installed")
    session = start(True)
    entry = SERVER if call is litellm_completion else _tool()
    entry = {name: value for name, value in entry.items() if name != "authorization_token"}
    call(providers, [{**entry, **fields}])
    _assert_no_secret(_wire(session))
    (stored,) = _post_call(session)["content"]["tools"]
    assert {name: stored[name] for name in kept} == kept


@pytest.mark.parametrize("written", [{"Type": "mcp"}, {"type": "MCP"}, {"type": "Mcp-Server"}])
def test_a_servers_type_in_other_capitals_names_a_server_too(
    written: dict[str, Any], providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    openai_plain(providers, [{**written, "server_label": "docs", "authorization": TOKEN}])
    _assert_no_secret(_wire(session))
    (stored,) = _post_call(session)["content"]["tools"]
    assert stored == {**written, "server_label": "docs", "authorization": REDACTED}


@pytest.mark.parametrize("fields", [fields for fields, _ in OTHER_CAPITALS], ids=OTHER_CAPITALS_IDS)
def test_a_credential_under_its_name_in_other_capitals_is_not_in_an_error(
    fields: dict[str, Any],
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    session = start(True)
    providers.status = 400
    providers.error = f"Unknown field, with {TOKEN}"
    with pytest.raises(openai.APIStatusError):
        openai_plain(providers, [{**_tool(), **fields}])
    _assert_no_secret(_wire(session))
    assert f"Unknown field, with {REDACTED}" in _error_text(session)


def _beside(entry: dict[str, Any], second: dict[str, Any], *, first: bool) -> dict[str, Any]:
    return {**second, **entry} if first else {**entry, **second}


@pytest.mark.parametrize("first", [True, False], ids=["before it", "after it"])
@pytest.mark.parametrize("second", ["_type", "Type", "type_", "TYPE"])
@pytest.mark.parametrize("value", [None, "", "function", 1])
@pytest.mark.parametrize("call", [openai_plain, litellm_completion])
def test_a_second_key_that_reads_as_type_hides_no_server(
    call: Callable[[Providers, list[Any]], Any],
    value: Any,
    second: str,
    first: bool,
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    if call is litellm_completion and litellm is None:
        pytest.skip("litellm is not installed")
    session = start(True)
    server, kept = (OPENAI_TOOL, OPENAI_STORED)
    if call is litellm_completion:
        server, kept = (ANTHROPIC_SERVER, ANTHROPIC_STORED)
    call(providers, [_beside(server, {second: value}, first=first)])
    _assert_no_secret(_wire(session))
    (stored,) = _post_call(session)["content"]["tools"]
    assert stored == {**kept, second: value}


@pytest.mark.parametrize("first", [True, False], ids=["before it", "after it"])
def test_a_second_key_that_says_server_hides_nothing_of_another_tool(
    first: bool, providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    tool = _beside(_code_interpreter(DOMAIN_SECRET), {"_type": "mcp"}, first=first)
    openai_plain(providers, [tool])
    _assert_no_secret(_wire(session))
    (stored,) = _post_call(session)["content"]["tools"]
    assert stored == {**_code_interpreter(REDACTED), "_type": "mcp"}


# Two fields whose names read the same: each holds a value of its own.
TWO_OF_A_NAME: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "authorization": (
        _tool(authorization=TOKEN, Authorization=ACCESS_TOKEN),
        _tool(authorization=REDACTED, Authorization=REDACTED),
    ),
    "headers": (
        _tool(headers={"X-Key": HEADER}, Headers={"X-Key": ID_TOKEN}),
        _tool(headers={"X-Key": REDACTED}, Headers={"X-Key": REDACTED}),
    ),
    "header names": (
        _tool(headers={"X-Key": HEADER, "x-key": ID_TOKEN}),
        _tool(headers={"X-Key": REDACTED, "x-key": REDACTED}),
    ),
    "api_key": (
        {"exa_ai_search": {"api_key": API_KEY, "api-key": KEY_STRING, "apiKey": TOKEN}},
        {"exa_ai_search": {"api_key": REDACTED, "api-key": REDACTED, "apiKey": REDACTED}},
    ),
    "a field on the way": (
        {
            "google_maps": {"auth_config": {"api_key": API_KEY}},
            "googleMaps": {"authConfig": {"apiKey": KEY_STRING}},
        },
        {
            "google_maps": {"auth_config": {"api_key": REDACTED}},
            "googleMaps": {"authConfig": {"apiKey": REDACTED}},
        },
    ),
}


@pytest.mark.parametrize("name", TWO_OF_A_NAME)
def test_two_fields_whose_names_read_the_same(name: str) -> None:
    tool, kept = TWO_OF_A_NAME[name]
    assert _stored_tool(tool) == kept
    given = [secret for secret in SECRETS if secret in json.dumps(tool)]
    assert len(given) >= 2
    text = credentials_given({"tools": [tool]}).taken_out_of(" ".join(given))
    assert text == " ".join([REDACTED] * len(given))


def test_two_labels_of_a_server_and_only_one_a_text() -> None:
    server = {"type": "mcp", "server_url": "no url", "server_label": "docs", "Server-Label": None}
    assert _stored_tool(server)["server_url"] == "named://unreadable/docs"
    assert _stored_tool(dict(reversed(server.items())))["server_url"] == "named://unreadable/docs"


@pytest.mark.parametrize("tools", [[[1, OPENAI_TOOL]], [1, [2, [OPENAI_TOOL]]]])
def test_a_tool_behind_a_number(tools: list[Any]) -> None:
    content = {"tools": tools, "input": None, "response": {}}
    _assert_no_secret(json.dumps(without_tool_credentials(content)))


@pytest.mark.parametrize("call", [openai_plain, litellm_completion])
def test_tools_in_a_list_within_the_list(
    call: Callable[[Providers, list[Any]], Any],
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    """litellm leaves them out of the request without a word, so that the call
    succeeds and is stored with them."""
    if call is litellm_completion and litellm is None:
        pytest.skip("litellm is not installed")
    session = start(True)
    tool, stored = (OPENAI_TOOL, OPENAI_STORED)
    if call is litellm_completion:
        tool, stored = (ANTHROPIC_SERVER, ANTHROPIC_STORED)
    call(providers, [[copy.deepcopy(tool)], ([copy.deepcopy(tool)],)])
    _assert_no_secret(_wire(session))
    assert _post_call(session)["content"]["tools"] == [[stored], [[stored]]]


# ----- a call that is reported long after it was made ---------------------------


def _environment(value: str) -> dict[str, Any]:
    entry = {"domain": "*.example.com", "transform": {"X-Key": value}}
    return {"type": "remote", "network": {"allowlist": [entry]}}


def _as_keywords(client: Any, **body: Any) -> Any:
    return client.interactions.create(**body)


def _as_a_request(client: Any, **body: Any) -> Any:
    return client.interactions.create(request={"body": body})


def _through_a_raw_view(client: Any, **body: Any) -> Any:
    return client.interactions.with_raw_response.create(**body).parse()


@pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here")
@pytest.mark.parametrize("create", [_as_keywords, _as_a_request, _through_a_raw_view])
@pytest.mark.parametrize(
    ("given", "change", "secret"),
    [
        pytest.param({"environment": _environment(HEADER)}, None, HEADER, id="environment"),
        pytest.param(
            {"environment": _environment(HEADER)},
            lambda body: body["environment"].clear(),
            HEADER,
            id="environment, emptied since",
        ),
        pytest.param(
            {"tools": [copy.deepcopy(INTERACTIONS_TOOL)]},
            lambda body: body["tools"][0].update(headers={"X-Api-Key": "another"}),
            HEADER,
            id="tool, changed since",
        ),
        pytest.param(
            {"tools": [copy.deepcopy(INTERACTIONS_TOOL)]},
            lambda body: body["tools"].clear(),
            BEARER,
            id="tools, emptied since",
        ),
    ],
)
def test_a_background_run_that_fails_and_quotes_what_its_create_gave(
    create: Callable[..., Any],
    given: dict[str, Any],
    change: Callable[[dict[str, Any]], None] | None,
    secret: str,
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    session = start(True)
    client = _genai(providers)
    body = copy.deepcopy(given)
    run = create(client, model=GEMINI_MODEL, input="hi", background=True, **body)
    assert secret in json.dumps(providers.sent[0])
    if change is not None:
        change(body)
    providers.failed = True
    providers.error = f"cannot use {secret} here"

    client.interactions.get(run.id)

    _assert_no_secret(_wire(session))
    response = _post_call(session)["content"]["response"]
    assert response["errors"] == [{"code": "internal", "message": f"cannot use {REDACTED} here"}]


@pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here")
def test_a_pending_run_keeps_no_credential_with_capture_off(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(False)
    client = _genai(providers)
    environment = _environment(HEADER)
    client.interactions.create(
        model=GEMINI_MODEL, input="hi", background=True, environment=environment
    )
    (run,) = session.pending_interactions.values()
    assert getattr(run._kwargs, "given", None) is None


@pytest.mark.skipif(litellm is None, reason="litellm is not installed")
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("make", "outcome"),
    [
        pytest.param(lambda tool: [tool], FOUND, id="list"),
        pytest.param(lambda tool: (each for each in [tool]), NO_TEXT, id="generator"),
        pytest.param(lambda tool: iter([tool]), NO_TEXT, id="iterator"),
    ],
)
def test_a_litellm_stream_made_with_no_session_and_read_in_one(
    make: Callable[[Any], Any],
    outcome: str,
    is_async: bool,
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """litellm sends the request at the first read, which is when the sensor
    first sees the call: an iterator among its arguments is used up by then."""
    session = start(True)
    providers.status = 400
    providers.error = f"cannot use {API_KEY} here"
    tool = {"googleMaps": {"authConfig": {"apiKey": API_KEY}}}
    request = {**_litellm_chat([]), "model": f"gemini/{GEMINI_MODEL}", "tools": make(tool)}

    async def read_async() -> None:
        client = _litellm_async_client(providers)
        stream = await litellm.acompletion(**request, stream=True, client=client)
        tool.clear()
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
        async for _ in stream:
            pass

    def read() -> None:
        stream = litellm.completion(**request, stream=True, client=_litellm_client(providers))
        tool.clear()
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
        list(stream)

    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    with pytest.raises(Exception, match=".") as raised:
        asyncio.run(read_async()) if is_async else read()
    assert API_KEY in str(raised.value)
    _assert_no_secret(_wire(session))
    text = _error_text(session)
    if outcome == FOUND:
        assert f"cannot use {REDACTED} here" in text
    else:
        assert text == type(raised.value).__name__


@pytest.mark.parametrize("at_call", [False, True], ids=["no session at the call", "a session"])
@pytest.mark.parametrize(
    ("make", "outcome"),
    [
        pytest.param(lambda server: [server], FOUND, id="list"),
        pytest.param(lambda server: iter([server]), NO_TEXT, id="iterator"),
    ],
)
def test_a_stream_manager_made_before_and_entered_later(
    make: Callable[[Any], Any],
    outcome: str,
    at_call: bool,
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which of the two states of a changed argument is sent depends on the
    release of the SDK. Both are looked for."""
    import anthropic

    session = start(True)
    providers.status = 400
    providers.error = f"cannot use {TOKEN} here"
    http = httpx.Client(transport=httpx.MockTransport(providers))
    client = anthropic.Anthropic(api_key="k", max_retries=0, http_client=http)
    server = dict(SERVER)
    if not at_call:
        monkeypatch.setattr(flightdeck_sensor, "_session", None)
    manager = client.beta.messages.stream(**_claude_request(make(server)))
    server.clear()
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    with pytest.raises(anthropic.APIStatusError), manager:
        pass
    _assert_no_secret(_wire(session))
    text = _error_text(session)
    if outcome == FOUND:
        assert f"cannot use {REDACTED} here" in text
    else:
        assert text == "BadRequestError"


def test_the_token_ids_of_an_embeddings_call_are_not_looked_at_one_by_one() -> None:
    """A request can hold hundreds of thousands, and this runs in the caller's
    thread."""
    ids = [[1, 2, 3], (4, 5)]
    stored = without_tool_credentials({"tools": None, "input": ids, "response": {}})["input"]
    assert [each is given for each, given in zip(stored, ids, strict=True)] == [True, True]


@pytest.mark.parametrize(
    "ids",
    [list(range(3000)), [list(range(1000))] * 3, (tuple(range(3000)),)],
    ids=["one", "3", "()"],
)
def test_nor_when_it_is_refused(ids: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Counted, not timed."""
    looked_into: list[int] = []
    look_into = tool_credentials._look_into
    monkeypatch.setattr(
        tool_credentials, "_look_into", lambda value: looked_into.append(1) or look_into(value)
    )
    assert not credentials_given({"input": ids, "model": "m"})
    assert len(looked_into) < 10


def test_a_tool_among_numbers_of_an_input_is_found() -> None:
    credentials = credentials_given({"input": [[1, 2, {"tools": [OPENAI_TOOL]}]]})
    assert credentials.taken_out_of(TOKEN) == REDACTED


def test_an_answer_that_reports_a_failure_when_not_all_can_be_looked_into() -> None:
    response = {"id": "r", "error": {"code": "x", "message": TOKEN}, "output": [{"error": TOKEN}]}
    content = {"tools": [OPENAI_TOOL], "input": "hi", "response": response}
    stored = without_tool_credentials(content, {"mcp_servers": iter([SERVER])})
    assert stored == {
        "tools": [OPENAI_STORED],
        "input": "hi",
        "response": {"id": "r", "error": REDACTED, "output": [{"error": REDACTED}]},
    }


@pytest.mark.parametrize(
    "make",
    [
        lambda: (each for each in [OPENAI_TOOL]),
        lambda: (OPENAI_TOOL,),
        lambda: collections.deque([OPENAI_TOOL]),
        lambda: [types.MappingProxyType(OPENAI_TOOL)],
        lambda: [{**OPENAI_TOOL, "headers": types.MappingProxyType(HEADERS)}],
        lambda: [{**OPENAI_TOOL, "headers": iter(HEADERS.items())}],
    ],
    ids=["generator", "tuple", "deque", "a mapping", "headers: a mapping", "headers: iterator"],
)
def test_the_content_of_a_call_with_tools_of_another_shape(
    make: Callable[[], Any], providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    # An SDK that cannot write one raises, and nothing is stored of it.
    with contextlib.suppress(TypeError):
        openai_plain(providers, make())
    _assert_no_secret(_wire(session))
    for event in [e for e in _events(session) if e["event_type"] == "post_call"]:
        (stored,) = event["content"]["tools"]
        assert (stored["authorization"], stored["server_url"]) == (REDACTED, SHOWN_URL)


# ----- how a text is searched ----------------------------------------------------


def test_a_value_is_replaced_before_the_text_is_cut(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    """A cut through the middle of a value would leave its beginning. The SDKs
    put a beginning of their own before the text, so the place of the cut in
    the URL is swept."""
    session = start(True)
    providers.status = 400
    paddings = range(100, 200, 4)
    for padding in paddings:
        providers.error = "x" * padding + URL
        with pytest.raises(openai.APIStatusError):
            openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])
    texts = [e["error"]["error_message"] for e in _events(session) if "error" in e]
    assert len(texts) == len(paddings)
    cut_in_the_url = [text for text in texts if text.endswith("...") and "https" in text[-30:]]
    assert cut_in_the_url
    for text in texts:
        assert "user:" not in text
        assert PASSWORD[:4] not in text


# The shortest piece of a value that is looked for.
PIECE = 5


def _pieces_in(text: str) -> list[str]:
    """The pieces of a secret in ``text``, at a cut."""
    return [
        secret
        for secret in SECRETS
        if any(f"{secret[:n]}..." in text for n in range(PIECE, len(secret)))
        or any(f"...{secret[-n:]}" in text for n in range(PIECE, len(secret)))
    ]


@pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here")
def test_the_sdks_own_validation_error_quotes_the_arguments_shortened(
    start: Callable[[bool], Session], providers: Providers
) -> None:
    """google-genai raises it before anything is sent, with the middle of the
    arguments left out. What follows a value moves the cut through it."""
    session = start(True)
    wrong: list[dict[str, Any]] = [{"url": [URL]}, {"url": URL, "headers": [HEADER]}]
    wrong += [{"headers": {"X-Key": [TOKEN, "9" * n]}} for n in range(1, 25)]
    cut = 0
    for fields in wrong:
        tool = {"type": "mcp_server", "name": "docs", **fields}
        with pytest.raises(ValueError, match="validation error") as raised:
            interactions_plain(providers, [tool])
        text = str(raised.value)
        cut += bool(_pieces_in(text))
        # The event's text is cut to 200 characters, a sub-agent's is not.
        stored = subagent_error(raised.value)["message"]
        assert _pieces_in(stored) == []
        _assert_no_secret(stored)
        assert "validation error" in stored
    assert cut >= 5, "too few cuts went through a value to say anything"
    assert providers.sent == []
    _assert_no_secret(_wire(session))
    assert _pieces_in(_wire(session)) == []


def test_a_short_value_is_not_taken_out_of_ordinary_words(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    providers.status = 400
    providers.error = "tools[1] is not valid: true, code 401"
    tool = {**OPENAI_TOOL, "headers": {"X-Version": "1", "X-On": "true"}}
    with pytest.raises(openai.APIStatusError):
        openai_plain(providers, [tool])
    assert providers.error in _error_text(session)


def test_a_stream_that_fails_midway_and_quotes_a_value(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    providers.fail_mid_stream = True
    providers.error = f"lost {URL}"
    with pytest.raises(openai.APIError):
        openai_stream(providers, [copy.deepcopy(OPENAI_TOOL)])
    _assert_no_secret(_wire(session))
    assert f"lost {SHOWN_URL}" in _error_text(session)


def test_arguments_that_are_not_stored_can_be_quoted_too(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    import anthropic

    session = start(True)
    providers.status = 400
    providers.error = f"mcp_servers.0: {URL} {TOKEN}"
    client = anthropic.Anthropic(
        api_key="k",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(providers)),
    )
    question = [{"role": "user", "content": "hi"}]
    with pytest.raises(anthropic.APIStatusError):
        client.beta.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=10,
            messages=question,  # type: ignore[arg-type]
            mcp_servers=[ANTHROPIC_SERVER],  # type: ignore[list-item]
        )
    with pytest.raises(openai.APIStatusError):
        _openai(providers).responses.create(
            model=OPENAI_MODEL, input="hi", extra_body={"tools": [OPENAI_TOOL]}
        )
    _assert_no_secret(_wire(session))
    texts = [e["error"]["error_message"] for e in _events(session) if "error" in e]
    assert [f"mcp_servers.0: {SHOWN_URL} {REDACTED}" in text for text in texts] == [True, True]


@pytest.mark.parametrize(
    ("call", "tool"),
    [
        (openai_plain, OPENAI_TOOL),
        (openai_stream, OPENAI_TOOL),
        pytest.param(
            interactions_plain,
            INTERACTIONS_TOOL,
            marks=pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here"),
        ),
    ],
)
def test_an_answer_that_reports_a_failure_and_quotes_a_value(
    call: Callable[[Providers, list[Any]], Any],
    tool: dict[str, Any],
    providers: Providers,
    start: Callable[[bool], Session],
) -> None:
    session = start(True)
    providers.failed = True
    providers.error = f"cannot reach {URL} with {HEADER}"
    call(providers, [copy.deepcopy(tool)])
    _assert_no_secret(_wire(session))
    stored = f"cannot reach {SHOWN_URL} with {REDACTED}"
    response = _post_call(session)["content"]["response"]
    if call is interactions_plain:
        assert response["errors"] == [{"code": "internal", "message": stored}]
    else:
        assert response["error"]["message"] == stored
        assert response["output"][0]["error"] == stored


def test_a_failure_in_the_conversation_that_quotes_a_value() -> None:
    """The items of an earlier answer, sent back as input."""
    failed = {"type": "mcp_call", "error": {"type": "http_error", "code": 401, "message": TOKEN}}
    said = {"role": "user", "content": f"why does {TOKEN} not work?"}
    content = {"tools": [OPENAI_TOOL], "input": [failed, said], "response": {}}
    before = copy.deepcopy(content)
    assert without_tool_credentials(content)["input"] == [
        {**failed, "error": {"type": "http_error", "code": 401, "message": REDACTED}},
        said,
    ]
    assert content == before


def test_a_sub_agent_a_refusal_ends_reports_none_of_them(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    pytest.importorskip("agents")
    from flightdeck_sensor.interceptor import openai_agents

    session = start(True)
    openai_agents.patch_openai_agents(quiet=True)
    try:
        providers.status = 400
        providers.error = f"cannot use {URL} with {TOKEN}"
        with pytest.raises(openai.APIStatusError):
            openai_agents_sdk(providers, [copy.deepcopy(OPENAI_TOOL)])
    finally:
        openai_agents.unpatch_openai_agents()
    posted = [call.args[0] for call in session.client.post_event.call_args_list]  # type: ignore[attr-defined]
    (end,) = [e for e in (*posted, *_events(session)) if e["event_type"] == "session_end"]
    assert f"cannot use {SHOWN_URL} with {REDACTED}" in end["error"]["message"]
    _assert_no_secret(json.dumps(posted))
    _assert_no_secret(_wire(session))


class _FrameworkError(Exception):
    """What a framework raises in place of the provider's exception."""


def _refused(providers: Providers) -> openai.APIStatusError:
    providers.status = 400
    providers.error = f"cannot use {TOKEN}"
    with pytest.raises(openai.APIStatusError) as raised:
        openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])
    return raised.value


def test_an_exception_a_framework_wraps_the_refusal_in(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    start(True)
    refusal = _refused(providers)
    try:
        raise _FrameworkError(f"the agent failed on {TOKEN!r}") from refusal
    except _FrameworkError as exc:
        wrapped = exc
    assert subagent_error(wrapped) == {
        "type": "_FrameworkError",
        "message": f"the agent failed on '{REDACTED}'",
    }
    assert subagent_error(ValueError(TOKEN))["message"] == TOKEN, "not from a call"


def test_the_exception_can_still_be_pickled_and_shows_none_of_them() -> None:
    credentials = credentials_given({"tools": [OPENAI_TOOL]})
    assert credentials.taken_out_of(f"a {TOKEN} b") == f"a {REDACTED} b"
    _assert_no_secret(repr(credentials))
    dumped = pickle.dumps(credentials)
    _assert_no_secret(dumped.decode("latin-1"))
    assert pickle.loads(dumped).taken_out_of("as it is") == "as it is"


def test_when_a_text_cannot_be_searched_the_exceptions_class_is_all_there_is(
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*states: Any) -> Any:
        raise ValueError(str(states))

    monkeypatch.setattr(base, "credentials_given", broken)
    session = start(True)
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        refusal = _refused(providers)
    assert _error_text(session) == "BadRequestError"
    assert subagent_error(refusal) == {"type": "BadRequestError", "message": ""}
    _assert_no_secret(caplog.text)
    assert "(ValueError at " in caplog.text


@pytest.mark.parametrize("fails", ["_to_read", "_materialised", "_snapshot"])
@pytest.mark.parametrize(
    ("call", "midway"),
    [
        (openai_plain, False),
        (openai_stream, False),
        (openai_stream, True),
        (openai_stream_helper, False),
        (openai_stream_helper, True),
        (openai_async, False),
        (openai_async_stream, False),
        (openai_async_stream, True),
        (openai_raw_view, False),
        (openai_streaming_view, False),
    ],
)
def test_an_error_of_a_call_whose_arguments_the_sensor_could_not_read(
    call: Callable[..., Any],
    midway: bool,
    fails: str,
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The tools are an iterator, which only the SDK can read by then: what
    it gives cannot be told, so nothing of the text is stored."""

    def broken(*arguments: Any, **_: Any) -> Any:
        raise ValueError(str(arguments))

    monkeypatch.setattr(base, fails, broken)
    session = start(True)
    providers.status, providers.fail_mid_stream = (200, True) if midway else (400, False)
    providers.error = f"cannot use {URL} with {TOKEN}"
    with (
        caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"),
        pytest.raises(openai.APIError) as raised,
    ):
        call(providers, iter([copy.deepcopy(OPENAI_TOOL)]))

    assert TOKEN in json.dumps(providers.sent[0]["tools"])
    assert TOKEN in str(raised.value), "the caller's exception was changed"
    _assert_no_secret(_wire(session))
    _assert_no_secret(caplog.text)
    # What the session_end of a sub-agent has that the exception ends.
    ended = subagent_error(raised.value)
    _assert_no_secret(json.dumps(ended))
    if "Failed to" not in caplog.text:
        pytest.skip("the SDK's helper reads the iterator before the sensor is asked")
    raised_as = type(raised.value).__name__
    assert ended == {"type": raised_as, "message": ""}
    assert _error_text(session).partition(" [")[0] == raised_as


def _failing_once(monkeypatch: pytest.MonkeyPatch, name: str, call: Callable[[], Any]) -> Any:
    """What ``call`` returns, made while the sensor's ``base.<name>`` fails."""

    def broken(*arguments: Any, **_: Any) -> Any:
        raise ValueError(str(arguments))

    with monkeypatch.context() as failing:
        failing.setattr(base, name, broken)
        return call()


reading_fails = pytest.mark.parametrize("fails", ["_to_read", "_materialised"])


@in_any_shape
@pytest.mark.parametrize("later", [False, True], ids=["reported now", "reported later"])
@pytest.mark.parametrize(
    ("fails", "beside"),
    [("_to_read", {"messages": []}), ("_snapshot", {})],
    ids=["reading another argument fails", "copying it fails"],
)
def test_nothing_is_searched_where_the_sensor_could_not_read_the_arguments(
    fails: str,
    beside: dict[str, Any],
    later: bool,
    arguments: dict[str, Any],
    secret: str,
    outcome: str,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever would be found: the text is left out, not searched."""
    session = start(True)

    def handed_over() -> dict[str, Any]:
        read = base.materialise_iterators({**arguments, **beside}, dict, "openai")
        return base._sending(session, read.kwargs)

    kwargs = _failing_once(monkeypatch, fails, handed_over)
    error = ValueError(f"cannot use {secret} here")
    assert base._storable_text(error, base.kept_of(kwargs, {}) if later else kwargs) == ""
    assert subagent_error(error) == {"type": "ValueError", "message": ""}


@pytest.mark.skipif(not HAS_INTERACTIONS, reason="no Interactions API here")
@reading_fails
@pytest.mark.parametrize("view", [False, True], ids=["plain", "raw view"])
def test_a_background_run_whose_arguments_the_sensor_could_not_read(
    view: bool,
    fails: str,
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run is reported by the ``get`` that finds it failed, long after the
    SDK read the iterator the tools were given as."""
    session = start(True)
    client = _genai(providers)

    def create() -> Any:
        request = _interaction(iter([copy.deepcopy(INTERACTIONS_TOOL)]))  # type: ignore[arg-type]
        if view:
            return client.interactions.with_raw_response.create(**request, background=True).parse()
        return client.interactions.create(**request, background=True)

    run = _failing_once(monkeypatch, fails, create)
    assert KEY in json.dumps(providers.sent[0]["tools"])
    providers.failed = True
    providers.error = f"cannot use {URL} with {' '.join(HEADERS.values())} {HEADER}"
    client.interactions.get(run.id)

    _assert_no_secret(_wire(session))
    event = _post_call(session)
    assert not event["has_content"]
    assert event.get("content") is None
    assert (event["tokens_input"], event["tokens_output"]) == (3, 2)


@pytest.mark.parametrize(
    "call", [openai_plain, openai_stream, openai_async, openai_async_stream, openai_raw_view]
)
def test_a_credential_after_the_point_where_the_sensor_stopped_reading(
    call: Callable[..., Any],
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The items read so far must not pass for all there are: the error would
    be searched for the credentials in those alone, and stored."""
    session = start(True)
    first = {"type": "function", "name": "f", "parameters": {"type": "object", "properties": {}}}
    second = {**OPENAI_TOOL, "server_label": "second", "authorization": None, "headers": None}
    given = [first, second, copy.deepcopy(OPENAI_TOOL)]
    real, taken = base._materialised, []

    def stops_at_the_second(value: Any, *arguments: Any) -> Any:
        if value is first or value is second:
            taken.append(value)
        if value is second:
            raise ValueError(str(value))
        return real(value, *arguments)

    monkeypatch.setattr(base, "_materialised", stops_at_the_second)
    providers.status = 400
    providers.error = f"tools[2]: cannot use {URL} with {TOKEN} and {HEADER}"
    with (
        caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"),
        pytest.raises(openai.BadRequestError, match=TOKEN) as raised,
    ):
        call(providers, iter(given))

    assert taken == [first, second], "the first item was read, and the second one was not"
    assert [tool["type"] for tool in providers.sent[0]["tools"]] == ["function", "mcp", "mcp"]
    assert providers.sent[0]["tools"][2] == OPENAI_TOOL
    _assert_no_secret(_wire(session))
    _assert_no_secret(caplog.text)
    assert _error_text(session) == "BadRequestError"
    assert subagent_error(raised.value) == {"type": "BadRequestError", "message": ""}


@pytest.mark.skipif(litellm is None, reason="litellm is not installed")
@pytest.mark.parametrize("fails", ["_to_read", "_materialised", "_snapshot"])
def test_the_copy_of_a_stream_whose_arguments_the_sensor_could_not_read(
    fails: str,
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """litellm's Gemini stream sends its request at its first read, and a copy
    sends one of its own: a call of its own, from the same arguments, whose
    iterator litellm has read by then."""
    session = start(True)
    providers.status, providers.error = 400, f"cannot use {API_KEY}"
    tools = iter([{"googleMaps": {"authConfig": {"apiKey": API_KEY}}}])
    request = {**_litellm_chat(tools), "model": f"gemini/{GEMINI_MODEL}"}  # type: ignore[arg-type]
    # litellm's own type, which the sensor reads again for the copy.
    request["messages"] = [litellm.Message(role="user", content="hi")]
    stream = _failing_once(
        monkeypatch,
        fails,
        lambda: litellm.completion(**request, stream=True, client=_litellm_client(providers)),
    )
    copied = copy.copy(stream)
    for read in (stream, copied):
        with pytest.raises(litellm.BadRequestError, match=API_KEY):
            list(read)

    assert API_KEY not in _wire(session)
    if providers.sent[0].get("tools") is None:
        pytest.skip("this litellm sends no tools that are given as an iterator")
    assert [API_KEY in json.dumps(sent) for sent in providers.sent] == [True, True]
    errors = [e["error"]["error_message"] for e in _events(session) if "error" in e]
    assert errors == ["BadRequestError"] * 2


class _Refused(Exception):
    """What the caller's own type raises for an answer it does not take."""


class _Particular(pydantic.BaseModel):
    @pydantic.model_validator(mode="wrap")
    @classmethod
    def _refuse(cls, value: Any, _handler: Any) -> Any:
        raise _Refused(f"not for {TOKEN}")


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("model", [OPENAI_MODEL, "gpt-4.1-nano"], ids=["asked for", "degraded to"])
@pytest.mark.parametrize("fails", [None, "_to_read", "_materialised"])
def test_an_answer_the_callers_type_refuses(
    fails: str | None,
    model: str,
    is_async: bool,
    providers: Providers,
    start: Callable[[bool], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``parse()`` reports that error once the call has returned, by the
    arguments the call was made with: the model it names is the one that was
    sent, also when the policy swapped it."""
    session = start(True)
    if model != OPENAI_MODEL:
        session.policy.set_degrade_model(model)
    providers.says = "{}"
    request = {**_request(iter([copy.deepcopy(OPENAI_TOOL)])), "text_format": _Particular}  # type: ignore[arg-type]

    def parse() -> str:
        with pytest.raises(_Refused) as raised:
            if is_async:
                asyncio.run(_async_openai(providers).responses.parse(**request))
            else:
                _openai(providers).responses.parse(**request)
        return str(subagent_error(raised.value)["message"])

    ended = parse() if fails is None else _failing_once(monkeypatch, fails, parse)
    assert TOKEN in json.dumps(providers.sent[0]["tools"])
    _assert_no_secret(_wire(session))
    assert ended == ("" if fails else f"not for {REDACTED}")
    assert _error_text(session) == ("_Refused" if fails else f"_Refused: not for {REDACTED}")
    (error,) = [e for e in _events(session) if e["event_type"] == "llm_error"]
    assert error["model"] == providers.sent[0]["model"] == model


# ----- what is left alone ------------------------------------------------------


@pytest.mark.parametrize(
    "tool",
    [
        {
            "type": "function",
            "name": "fetch",
            "description": "Fetches a URL",
            "parameters": FUNCTION_PARAMETERS,
            "strict": False,
        },
        {"type": "web_search", "user_location": {"type": "approximate", "country": "FR"}},
        {"type": "code_interpreter", "container": {"type": "auto", "file_ids": ["f_1"]}},
    ],
    ids=lambda tool: tool["type"],
)
def test_every_other_tool_is_stored_as_it_was_sent(
    tool: dict[str, Any], providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    openai_plain(providers, [copy.deepcopy(tool), copy.deepcopy(OPENAI_TOOL)])
    stored = _post_call(session)["content"]["tools"]
    assert json.dumps(stored) == json.dumps([tool, OPENAI_STORED])


def test_a_key_in_a_message_is_content(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    _openai(providers).responses.create(model=OPENAI_MODEL, input=f"use {URL}")
    assert _post_call(session)["content"]["input"] == f"use {URL}"


# ----- the entries themselves ----------------------------------------------------


def _stored_tool(tool: Any) -> Any:
    content = {"tools": [tool], "input": None, "response": {}}
    return without_tool_credentials(content)["tools"][0]


@pytest.mark.parametrize(
    ("fields", "stored"),
    [
        ({"authorization": None, "headers": None}, {"authorization": None, "headers": None}),
        ({"headers": {}}, {"headers": {}}),
        ({"headers": {"X-Key": None}}, {"headers": {"X-Key": None}}),
        ({"headers": [["X-Key", HEADER]]}, {"headers": REDACTED}),
        ({"headers": f"X-Key: {HEADER}"}, {"headers": REDACTED}),
        ({"authorization": {"token": TOKEN}}, {"authorization": REDACTED}),
        ({"server_url": None}, {"server_url": None}),
        ({"server_url": [URL]}, {"server_url": REDACTED}),
        # Not a readable URL: its text may hold a password anywhere.
        ({"server_url": f"https:/u:{PASSWORD}@h/mcp"}, {"server_url": "named://unreadable/docs"}),
        ({"server_url": f"litellm_proxy?k={KEY}"}, {"server_url": "named://unreadable/docs"}),
        # litellm's own gateway is no URL, and holds nothing to replace.
        ({"server_url": "litellm_proxy"}, {"server_url": "litellm_proxy"}),
        ({"server_url": "litellm_proxy/"}, {"server_url": "litellm_proxy/"}),
        ({"server_url": "litellm_proxy/mcp/a,b"}, {"server_url": "litellm_proxy/mcp/a,b"}),
        # Any other name can be a key put there by mistake.
        ({"server_url": KEY}, {"server_url": "named://unreadable/docs"}),
        ({"server_url": f"litellm_proxy{KEY}"}, {"server_url": "named://unreadable/docs"}),
        # A reference stands for a value the text does not hold.
        (
            {"server_url": f"https://h.example/${{TENANT:-{KEY}}}/mcp?k={KEY}"},
            {"server_url": "https://h.example/${TENANT}/mcp"},
        ),
        ({"connector_id": "connector_gmail"}, {"connector_id": "connector_gmail"}),
        ({"tunnel_id": "tunnel_1"}, {"tunnel_id": "tunnel_1"}),
    ],
)
def test_a_field_of_an_entry(fields: dict[str, Any], stored: dict[str, Any]) -> None:
    entry = {"type": "mcp", "server_label": "docs"}
    assert _stored_tool({**entry, **fields}) == {**entry, **stored}


@pytest.mark.parametrize("tool", ["a string", None, 3, {"type": ["mcp"]}, {"type": {"a": 1}}, {}])
def test_an_entry_of_another_shape_is_left_as_it_is(tool: Any) -> None:
    assert _stored_tool(tool) == tool


@pytest.mark.parametrize("field", ["output", "instructions", "steps"])
def test_the_items_of_a_conversation_that_list_tools_are_covered(field: str) -> None:
    message = {"role": "user", "content": "hi"}
    content = {
        "tools": None,
        "input": [message, *ITEMS],
        "response": {"id": "r", field: [message, *ITEMS]},
    }
    before = copy.deepcopy(content)
    assert without_tool_credentials(content) == {
        "tools": None,
        "input": [message, *STORED_ITEMS],
        "response": {"id": "r", field: [message, *STORED_ITEMS]},
    }
    assert content == before


@pytest.mark.parametrize("item", range(len(ITEMS)))
def test_an_input_that_is_one_item(item: int) -> None:
    content = {"tools": None, "input": ITEMS[item], "response": {}}
    assert without_tool_credentials(content)["input"] == STORED_ITEMS[item]


def test_an_item_of_a_request_that_lists_tools(
    providers: Providers, start: Callable[[bool], Session]
) -> None:
    session = start(True)
    items = [copy.deepcopy(ITEMS[0]), {"role": "user", "content": "hi"}]
    before = copy.deepcopy(items)
    _openai(providers).responses.create(model=OPENAI_MODEL, input=items)  # type: ignore[arg-type]
    assert TOKEN in json.dumps(providers.sent[0]["input"])
    assert items == before
    _assert_no_secret(_wire(session))
    assert _post_call(session)["content"]["input"] == [STORED_ITEMS[0], items[1]]


@pytest.mark.parametrize(
    ("transform", "stored"),
    [
        ({"Authorization": BEARER}, {"Authorization": REDACTED}),
        ([{"X-A": HEADER}, {"X-B": TOKEN}], [{"X-A": REDACTED}, {"X-B": REDACTED}]),
        (None, None),
    ],
)
def test_the_environment_an_interaction_repeats(transform: Any, stored: Any) -> None:
    def response(value: Any) -> dict[str, Any]:
        entry = {"domain": "*.example.com", "credential": "cred_1", "transform": value}
        network = {"allowlist": [entry]}
        env = {"PLAIN": {"value": "x"}, "KEPT": {"credential": "cred_2"}}
        return {"id": "i", "environment": {"type": "remote", "env": env, "network": network}}

    content = {"tools": None, "input": None, "response": response(transform)}
    assert without_tool_credentials(content)["response"] == response(stored)


@pytest.mark.parametrize("environment", ["env_1", None, {"network": "disabled"}, {"network": {}}])
def test_an_environment_without_headers_is_left_as_it_is(environment: Any) -> None:
    response = {"environment": environment}
    content = {"tools": None, "input": None, "response": response}
    assert without_tool_credentials(content)["response"] == response


# ----- the SDKs' own types -------------------------------------------------------
#
# What the installed SDKs let a request, or an answer that repeats it, carry.
# Two tests keep the list of credentials whole as releases add to it: the first
# looks at every tool there is, but only at fields that read like a secret; the
# second at every field, but only of the types that hold one.

# A field whose name reads like a secret. ``max_tokens`` and its like count.
_READS_LIKE_A_SECRET = re.compile(
    "secret|api_?key|token(?!s)|authori[sz]ation|passw|credential|headers|bearer|cookie|auth_"
)
# Those that are none, and why.
NOT_CREDENTIALS = {
    "api_key_secret": "names a secret in Google's Secret Manager",
    "api_key_secret_version": "names a secret in Google's Secret Manager",
    "credential_secret": "names a secret in Google's Secret Manager",
    "credential": "the id of a credential Google keeps",
    "auth_type": "the kind of authentication",
    "continuation_token": "Google's own, to go on with an answer",
    "widget_context_token": "Google's own, to draw a map in the caller's page",
    # Only there: a tool's own ``token`` would be one.
    "Logprob.token": "a piece of the model's text",
    "LogprobTopLogprob.token": "a piece of the model's text",
}


# The first google-genai whose Interactions types are in ``_gaos``, a private
# module: from there on its absence is a move the tests below must follow.
_GAOS_SINCE = (2, 9)


def _type_named(where: str) -> Any:
    module, _, name = where.rpartition(".")
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError):
        if "._gaos." in where and HAS_GENAI:
            release = tuple(int(n) for n in version("google-genai").split(".")[:2])
            assert release < _GAOS_SINCE, f"google-genai has no {where} any more"
        return None


def _is_class_with_fields(found: Any) -> bool:
    # A TypedDict has ``__total__``; ``typing.is_typeddict`` does not know
    # those of typing_extensions, which the SDKs use.
    return isinstance(found, type) and (
        hasattr(found, "model_fields") or hasattr(found, "__total__")
    )


def _fields_of(found: Any) -> dict[str, Any]:
    if hasattr(found, "model_fields"):
        return {name: field.annotation for name, field in found.model_fields.items()}
    return get_type_hints(found)


def _classes_in(annotation: Any) -> list[Any]:
    """The classes with fields an annotation is made of, whatever unions,
    lists and aliases it wraps them in."""
    if _is_class_with_fields(annotation):
        return [annotation]
    alias = getattr(annotation, "__value__", None)
    if alias is not None:
        return _classes_in(alias)
    return [found for part in get_args(annotation) for found in _classes_in(part)]


class Leaf(NamedTuple):
    owner: str
    path: tuple[str, ...]
    # The ``type`` of the entry it is in, and of the fields on the way.
    types: tuple[str | None, ...]
    is_map: bool


def _type_of(fields: dict[str, Any]) -> str | None:
    values = get_args(fields.get("type"))
    while values and not isinstance(values[0], str):
        values = get_args(values[0])
    return values[0] if values else None


def _secret_leaves(
    found: Any, path: tuple[str, ...] = (), types: tuple[str | None, ...] = (), seen: Any = ()
) -> Iterator[Leaf]:
    """Every field below ``found`` that reads like a secret or that the SDK
    marks as sensitive, and holds a value and not further fields."""
    if found in seen:
        return
    fields = _fields_of(found)
    types = (*types, _type_of(fields))
    sensitive = getattr(found, "_sensitive_fields", ())
    for name, annotation in fields.items():
        inner = _classes_in(annotation)
        for other in inner:
            yield from _secret_leaves(other, (*path, name), types, (*seen, found))
        # The ``value`` of an entry of ``domain_secrets`` reads like one there.
        read = f"{path[-1]}.{name}" if name == "value" and path else name
        if not inner and (name in sensitive or _READS_LIKE_A_SECRET.search(read)):
            is_map = "Dict[" in str(annotation) or "dict[" in str(annotation)
            yield Leaf(found.__name__, (*path, name), types, is_map or name == "transform")


def _holding(leaf: Leaf, value: str) -> dict[str, Any]:
    """The JSON with ``value`` in the place of ``leaf``."""
    held: Any = {"X-Key": value} if leaf.is_map else value
    for name, kind in zip(reversed(leaf.path), reversed(leaf.types), strict=True):
        held = {name: held} if kind is None or name == "type" else {"type": kind, name: held}
    assert isinstance(held, dict)
    return held


# part of the content -> the types it is made of
SDK_TYPES = {
    "tools": (
        "openai.types.responses.ToolParam",
        "openai.types.responses.Tool",
        "openai.types.chat.ChatCompletionToolUnionParam",
        "anthropic.types.beta.BetaToolUnionParam",
        "anthropic.types.beta.BetaRequestMCPServerURLDefinitionParam",
        "google.genai.types.Tool",
        "google.genai._gaos.types.interactions.tool.Tool",
        "google.genai._interactions.types.tool.Tool",
    ),
    "input": (
        "openai.types.responses.ResponseInputItemParam",
        "google.genai._gaos.types.interactions.step.Step",
    ),
    "response": (
        "openai.types.responses.Response",
        "google.genai._gaos.types.interactions.interaction.Interaction",
    ),
}
_SDK_PARTS = [(part, where) for part, places in SDK_TYPES.items() for where in places]


@pytest.mark.parametrize(("part", "where"), _SDK_PARTS, ids=[where for _, where in _SDK_PARTS])
def test_every_field_that_reads_like_a_secret_is_replaced_or_known_to_be_none(
    part: str, where: str
) -> None:
    found = _type_named(where)
    if found is None:
        pytest.skip("this release has no such type")
    classes = _classes_in(found)
    assert classes, "the type is built in a way this test cannot read"
    leaves = {leaf for entry in classes for leaf in _secret_leaves(entry)}
    wrong = []
    for leaf in sorted(leaves, key=str):
        content = {"tools": None, "input": None, "response": None, part: _holding(leaf, "S3CRET")}
        stays = "S3CRET" in json.dumps(without_tool_credentials(content)[part])
        names = {leaf.path[-1], f"{leaf.owner}.{leaf.path[-1]}"}
        if stays != bool(names & NOT_CREDENTIALS.keys()):
            wrong.append(f"{leaf.owner}: {'.'.join(leaf.path)}")
    assert wrong == [], (
        "each of these can hold a credential and is stored: replace it in "
        "interceptor/tool_credentials.py, or say in NOT_CREDENTIALS why it is none"
    )


_OPENAI = "openai.types.responses"
_INTERACTIONS = "google.genai._gaos.types.interactions"
KNOWN_FIELDS = {
    f"{_OPENAI}.tool_param.Mcp": {
        "allowed_callers",
        "allowed_tools",
        "authorization",
        "connector_id",
        "defer_loading",
        "headers",
        "require_approval",
        "server_description",
        "server_label",
        "server_url",
        "tunnel_id",
        "type",
    },
    f"{_OPENAI}.tool_param.CodeInterpreterContainerCodeInterpreterToolAuto": {
        "file_ids",
        "memory_limit",
        "network_policy",
        "type",
    },
    f"{_OPENAI}.container_auto_param.ContainerAutoParam": {
        "file_ids",
        "memory_limit",
        "network_policy",
        "skills",
        "type",
    },
    f"{_OPENAI}.container_network_policy_allowlist_param.ContainerNetworkPolicyAllowlistParam": {
        "allowed_domains",
        "domain_secrets",
        "type",
    },
    f"{_OPENAI}.container_network_policy_domain_secret_param"
    ".ContainerNetworkPolicyDomainSecretParam": {"domain", "name", "value"},
    "anthropic.types.beta.BetaRequestMCPServerURLDefinitionParam": {
        "authorization_token",
        "name",
        "tool_configuration",
        "type",
        "url",
    },
    f"{_INTERACTIONS}.mcpserver.MCPServer": {
        "allowed_tools",
        "defer_loading",
        "headers",
        "name",
        "type",
        "url",
    },
    f"{_INTERACTIONS}.exaaisearchconfig.ExaAISearchConfig": {"api_key", "custom_config"},
    f"{_INTERACTIONS}.parallelaisearchconfig.ParallelAISearchConfig": {"api_key", "custom_config"},
    f"{_INTERACTIONS}.allowlistentry.AllowlistEntry": {"credential", "domain", "transform"},
    "google.genai.types.McpServer": {"name", "streamable_http_transport"},
    "google.genai.types.StreamableHttpTransport": {
        "headers",
        "sse_read_timeout",
        "terminate_on_close",
        "timeout",
        "url",
    },
    "google.genai.types.ToolExaAiSearch": {"api_key", "custom_configs"},
    "google.genai.types.ToolParallelAiSearch": {
        "api_key",
        "custom_configs",
        "enable_data_retention",
        "enable_zero_data_retention",
    },
    "google.genai.types.GoogleMaps": {"auth_config", "enable_widget", "grounding_types"},
    "google.genai.types.ExternalApi": {
        "api_auth",
        "api_spec",
        "auth_config",
        "elastic_search_params",
        "endpoint",
        "simple_search_params",
    },
    "google.genai.types.AuthConfig": {
        "api_key",
        "api_key_config",
        "auth_type",
        "google_service_account_config",
        "http_basic_auth_config",
        "oauth_config",
        "oidc_config",
    },
    "google.genai.types.ApiKeyConfig": {
        "api_key_secret",
        "api_key_string",
        "http_element_location",
        "name",
    },
    "google.genai.types.ApiAuthApiKeyConfig": {"api_key_secret_version", "api_key_string"},
    "google.genai.types.AuthConfigHttpBasicAuthConfig": {"credential_secret"},
    "google.genai.types.AuthConfigOauthConfig": {"access_token", "service_account"},
    "google.genai.types.AuthConfigOidcConfig": {"id_token", "service_account"},
    "google.genai.types.AuthConfigGoogleServiceAccountConfig": {"service_account"},
}


# The OTLP receiver replaces the same fields in what it is sent
# (ingestion/internal/genai/tool_credentials.go) and passes the same cases.
CONTRACT = json.loads(
    (
        pathlib.Path(__file__).resolve().parents[3] / "contracts" / "tool_credentials_vectors.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", CONTRACT["cases"], ids=lambda case: case["id"])
def test_the_cases_shared_with_the_receiver(case: dict[str, Any]) -> None:
    content = {"tools": case["sent"], "input": None, "response": None}
    stored = without_tool_credentials(content)["tools"]
    assert stored == case["stored"]
    assert not [secret for secret in CONTRACT["secrets"] if secret in json.dumps(stored)]


def test_the_tools_an_entry_lists_are_looked_into_for_an_error() -> None:
    named = {"type": "mcp_toolset", "tools": ["search"]}
    given = credentials_given({"tools": [{"tools": [OPENAI_TOOL]}, named]})
    quoted = f"search failed: {TOKEN}, {HEADER}, {URL}"
    assert given.taken_out_of(quoted) == f"search failed: {REDACTED}, {REDACTED}, {SHOWN_URL}"
    with pytest.raises(tool_credentials.NotLookedIntoError):
        credentials_given({"tools": [{"tools": [json.dumps(OPENAI_TOOL)]}]})


@pytest.mark.parametrize("where", KNOWN_FIELDS)
def test_a_type_that_holds_a_credential_has_no_field_nobody_has_looked_at(where: str) -> None:
    found = _type_named(where)
    if found is None:
        pytest.skip("this release has no such type")
    assert set(_fields_of(found)) - KNOWN_FIELDS[where] == set()
