"""The credentials of an MCP server that a request names are not stored.

A request can name an MCP server the provider connects to by itself, with a
token, header values, or a password or key in the server's URL. With capture
on the request is stored as the provider received it, except for these
(ARCHITECTURE.md, Content Capture > Credentials of a hosted MCP server).

Each path is driven through the real SDK over a mocked provider at the HTTP
boundary, which repeats the request's tools in its answer as they were sent.
The checks are the same for all: no event holds one of the values anywhere,
the stored tools are the sent ones but for them, the provider received the
values, and the caller's own objects still hold them.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import importlib.util
import json
import logging
from typing import TYPE_CHECKING, Any, NamedTuple, get_type_hints

import httpx
import openai
import pytest

import flightdeck_sensor
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor import mcp_credentials
from flightdeck_sensor.interceptor.anthropic import (
    patch_anthropic_classes,
    unpatch_anthropic_classes,
)
from flightdeck_sensor.interceptor.mcp_credentials import without_mcp_credentials
from flightdeck_sensor.interceptor.openai import patch_openai_classes, unpatch_openai_classes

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

PASSWORD = "PASSWORD-7f3a91"
KEY = "QUERYKEY-91bc27"
BEARER = "BEARER-5d20e4"
HEADER = "HEADERVALUE-c4e815"
TOKEN = "TOKEN-2b6f73"
SECRETS = (PASSWORD, KEY, BEARER, HEADER, TOKEN)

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

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        path = request.url.path
        if request.method == "POST" and not path.endswith("/count_tokens"):
            self.sent.append(body)
        if self.status != 200:
            error = {"message": "MCP server 'docs' failed", "type": "external_connector_error"}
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
        text = {"type": "output_text", "text": "hello", "annotations": []}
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
        if not body.get("stream"):
            return httpx.Response(200, json=whole)
        started = {**whole, "status": "in_progress", "output": [], "usage": None}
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

    model = OpenAIResponsesModel(model=OPENAI_MODEL, openai_client=_async_openai(providers))
    hosted = [agents.HostedMCPTool(tool_config=tool) for tool in tools]
    agent = agents.Agent(name="a", instructions="Be brief.", model=model, tools=hosted)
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


def litellm_responses_bridged(providers: Providers, tools: list[Any]) -> Any:
    """litellm asks Anthropic and builds the Responses answer itself."""
    request = _litellm_responses(tools, f"anthropic/{CLAUDE_MODEL}")
    return litellm.responses(**request, client=_litellm_client(providers))


def _genai(providers: Providers) -> Any:
    from google import genai

    transport = httpx.MockTransport(providers)
    options = genai_types.HttpOptions(
        httpx_client=httpx.Client(transport=transport),
        httpx_async_client=httpx.AsyncClient(transport=transport),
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


def _as_tools(body: dict[str, Any]) -> Any:
    return body["tools"]


def _as_mcp_servers(body: dict[str, Any]) -> Any:
    return body["mcp_servers"]


class Path(NamedTuple):
    call: Callable[[Providers, list[Any]], Any]
    tool: dict[str, Any]
    # What is stored of it when the answer's own ``tools`` repeat it, too.
    repeated: dict[str, Any] | None = None
    # What the provider received of the tool, and the values in it.
    received: Callable[[dict[str, Any]], Any] = _as_tools
    values: tuple[str, ...] = SECRETS


IN_URL_AND_HEADERS = (PASSWORD, KEY, BEARER, HEADER)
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
}
LITELLM_RESPONSES_PATHS = {
    **{
        call.__name__: Path(call, OPENAI_TOOL, OPENAI_STORED)
        for call in (litellm_responses, litellm_responses_stream, litellm_aresponses)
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
    for value in (HEADERS["Authorization"], HEADER, TOKEN):
        text = text.replace(value, REDACTED)
    return text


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
    assert "mcp.example.com" not in wire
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
    # The SDK's dump of an answer adds the fields the provider left out.
    assert {name: stored[name] for name in path.repeated} == path.repeated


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
    stored = without_mcp_credentials({"tools": None, "input": None, "response": response})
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

    monkeypatch.setattr(mcp_credentials, "shown_form", broken)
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
    assert "reported without its content (ValueError)" in warning.getMessage()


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
    return without_mcp_credentials(content)["tools"][0]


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
        ({"server_url": "litellm_proxy"}, {"server_url": "named://unreadable/docs"}),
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


@pytest.mark.parametrize("field", ["output", "instructions", "steps"])
def test_the_items_of_a_conversation_that_list_tools_are_covered(field: str) -> None:
    message = {"role": "user", "content": "hi"}
    content = {
        "tools": None,
        "input": [message, *ITEMS],
        "response": {"id": "r", field: [message, *ITEMS]},
    }
    before = copy.deepcopy(content)
    assert without_mcp_credentials(content) == {
        "tools": None,
        "input": [message, *STORED_ITEMS],
        "response": {"id": "r", field: [message, *STORED_ITEMS]},
    }
    assert content == before


@pytest.mark.parametrize("item", range(len(ITEMS)))
def test_an_input_that_is_one_item(item: int) -> None:
    content = {"tools": None, "input": ITEMS[item], "response": {}}
    assert without_mcp_credentials(content)["input"] == STORED_ITEMS[item]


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


# ----- the SDKs' own types -------------------------------------------------------
#
# A field a release adds to an entry can be a credential: this fails until
# somebody has looked and added it here, and where it is one to
# interceptor/mcp_credentials.py.


def _fields(module: str, name: str) -> set[str]:
    found = getattr(importlib.import_module(module), name)
    model_fields = getattr(found, "model_fields", None)
    return set(model_fields if model_fields is not None else get_type_hints(found))


KNOWN_FIELDS = {
    ("openai.types.responses.tool_param", "Mcp"): {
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
    (
        "anthropic.types.beta.beta_request_mcp_server_url_definition_param",
        "BetaRequestMCPServerURLDefinitionParam",
    ): {"authorization_token", "name", "tool_configuration", "type", "url"},
    ("google.genai._gaos.types.interactions.mcpserver", "MCPServer"): {
        "allowed_tools",
        "defer_loading",
        "headers",
        "name",
        "type",
        "url",
    },
    ("google.genai.types", "McpServer"): {"name", "streamable_http_transport"},
    ("google.genai.types", "StreamableHttpTransport"): {
        "headers",
        "sse_read_timeout",
        "terminate_on_close",
        "timeout",
        "url",
    },
}


@pytest.mark.parametrize(
    ("where", "known"), KNOWN_FIELDS.items(), ids=lambda v: v[-1] if (isinstance(v, tuple)) else ""
)
def test_the_installed_sdk_has_no_field_nobody_has_looked_at(
    where: tuple[str, str], known: set[str]
) -> None:
    try:
        fields = _fields(*where)
    except (ImportError, AttributeError):
        pytest.skip("this release has no such type")
    assert fields - known == set()
