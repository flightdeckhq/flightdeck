"""A hosted tool's credential that comes back in the content of a later call.

A provider can refuse a call and quote the request in its error, the
credentials a hosted tool was given included. That text then travels: a
framework hands a sub-agent's refusal to its parent as a tool's result, an
application adds it to the conversation and asks again. The later call gives
no hosted tool, so nothing in its own arguments names the credential
(ARCHITECTURE.md, Content Capture > Credentials for hosted tools).

Each test makes real SDK calls to a provider mocked at the HTTP boundary, with
the sensor's own queue and client posting to a server on this machine, and
looks through the bodies that server received.
"""

from __future__ import annotations

import asyncio
import collections
import copy
import json
import logging
import string
import threading
import time
import types
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus

import httpx
import pytest

import flightdeck_sensor
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.core.types import SensorConfig, SubagentMessage
from flightdeck_sensor.interceptor import tool_credentials
from flightdeck_sensor.interceptor.tool_credentials import credentials_given
from flightdeck_sensor.transport.body_limit import MAX_EVENT_BODY_BYTES, serialize_event
from flightdeck_sensor.transport.client import ControlPlaneClient

from . import test_tool_credentials as credentials
from .test_tool_credentials import (
    ANTHROPIC_SERVER,
    BEARER,
    CLAUDE_MODEL,
    GEMINI_MODEL,
    OPENAI_MODEL,
    OPENAI_TOOL,
    SHOWN_URL,
    TOKEN,
    URL,
    Path,
    Providers,
    every_path,
    litellm,
    openai_plain,
    providers,  # noqa: F401
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

start = credentials.start

# How long a test waits for the sensor to send what it was given. It takes
# milliseconds; on a machine with much else to do one event can take as long as the
# sensor's client allows, two attempts of 10 s, and a test reads a few at once.
_SENT_WITHIN_SECS = 60.0
# How long the start of a thread is waited for. It takes less than a millisecond.
_RUNS_WITHIN_SECS = 10.0


@pytest.fixture(autouse=True)
def one_thread_starts_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A thread starts when the one before it has come to its own code. Under coverage
    each installs a trace function first, and Python 3.11 refuses it to a thread while
    another is at it, which ends that thread. These tests start the sensor's threads
    and those of the servers on this machine next to each other, and a sensor without
    the one of its event queue sends nothing."""
    start_of_its_own = threading.Thread.start
    one_at_a_time = threading.RLock()

    def start_and_wait(thread: threading.Thread) -> None:
        run, runs = thread.run, threading.Event()

        def noted_run() -> None:
            runs.set()
            run()

        thread.run = noted_run  # type: ignore[method-assign]
        with one_at_a_time:
            start_of_its_own(thread)
            runs.wait(_RUNS_WITHIN_SECS)

    monkeypatch.setattr(threading.Thread, "start", start_and_wait)


class ControlPlane:
    """What a session sent, read at the server that received it."""

    def __init__(self, session: Session, requests: list[dict[str, Any]]) -> None:
        self.session = session
        self._requests = requests

    def wait_until_sent(self) -> None:
        """The sensor's own flush gives up after 3 s and says so in the log alone. A
        test would read too little then, and find no credential in it."""
        queue = self.session.event_queue
        deadline = time.monotonic() + _SENT_WITHIN_SECS
        while queue._queue.unfinished_tasks:
            assert time.monotonic() < deadline, "the sensor has not sent its events"
            queue.flush()

    def events(self, event_type: str | None = None) -> list[dict[str, Any]]:
        self.wait_until_sent()
        sent = [r["body"] for r in self._requests if r["path"] == "/v1/events"]
        return [e for e in sent if event_type in (None, e["event_type"])]

    def text(self) -> str:
        return json.dumps(self.events())


@pytest.fixture
def sending(
    start: Callable[[bool], Session],  # noqa: F811
    mock_control_plane: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., ControlPlane]]:
    """Starts a session with every SDK used here patched, whose events go
    over HTTP to a server on this machine."""
    begun: list[Session] = []

    def begin(*, capture: bool = True) -> ControlPlane:
        start(capture)
        config = SensorConfig(
            server=mock_control_plane["url"],
            token="tok",
            agent_flavor="later-content",
            agent_type="production",
            quiet=True,
            capture_prompts=capture,
        )
        session = Session(config, ControlPlaneClient(mock_control_plane["url"], "tok"))
        monkeypatch.setattr(flightdeck_sensor, "_session", session)
        begun.append(session)
        return ControlPlane(session, mock_control_plane["requests"])

    yield begin
    for session in begun:
        session.event_queue.close()


def _refusal(providers: Providers, call: Callable[[], Any], quoting: str) -> str:  # noqa: F811
    """The text of the exception a refused call raises, for a provider whose
    error says ``quoting``."""
    providers.status, providers.error = 400, quoting
    with pytest.raises(Exception, match=".") as raised:
        call()
    providers.status, providers.error = 200, "MCP server 'docs' failed"
    return str(raised.value)


# ----- the later call -----------------------------------------------------------
#
# Each gives no hosted tool, and carries a text as the system prompt, as what the
# user said and as what a tool returned.


def _with_openai_responses(providers: Providers, text: str) -> None:  # noqa: F811
    call = {"type": "function_call", "call_id": "c", "name": "ask", "arguments": "{}"}
    result = {"type": "function_call_output", "call_id": "c", "output": text}
    credentials._openai(providers).responses.create(
        model=OPENAI_MODEL,
        instructions=text,
        input=[{"role": "user", "content": text}, call, result],  # type: ignore[list-item]
    )


def _chat_messages(text: str) -> list[dict[str, Any]]:
    function = {"name": "ask", "arguments": "{}"}
    return [
        {"role": "system", "content": text},
        {"role": "user", "content": text},
        {
            "role": "assistant",
            "tool_calls": [{"id": "c", "type": "function", "function": function}],
        },
        {"role": "tool", "tool_call_id": "c", "content": text},
    ]


def _with_openai_chat(providers: Providers, text: str) -> None:  # noqa: F811
    credentials._openai(providers).chat.completions.create(
        model=OPENAI_MODEL,
        messages=_chat_messages(text),  # type: ignore[arg-type]
    )


def _with_anthropic(providers: Providers, text: str) -> None:  # noqa: F811
    import anthropic

    http = httpx.Client(transport=httpx.MockTransport(providers))
    client = anthropic.Anthropic(api_key="k", max_retries=0, http_client=http)
    result = {"type": "tool_result", "tool_use_id": "c", "is_error": True, "content": text}
    client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=10,
        system=text,
        messages=[
            {"role": "user", "content": text},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "c", "name": "ask", "input": {}}],
            },
            {"role": "user", "content": [result]},  # type: ignore[list-item]
        ],
    )


def _with_litellm(providers: Providers, text: str) -> None:  # noqa: F811
    # The oldest litellm sends no conversation with a tool's result without tools.
    ask = {"name": "ask", "parameters": {"type": "object", "properties": {}}}
    litellm.completion(
        model=f"anthropic/{CLAUDE_MODEL}",
        messages=_chat_messages(text),
        tools=[{"type": "function", "function": ask}],
        api_key="k",
        client=credentials._litellm_client(providers),
    )


def _with_gemini(providers: Providers, text: str) -> None:  # noqa: F811
    part = {"function_response": {"name": "ask", "response": {"error": text}}}
    credentials._genai(providers).models.generate_content(
        model=GEMINI_MODEL,
        contents=[
            {"role": "user", "parts": [{"text": text}]},
            {"role": "user", "parts": [part]},
        ],
        config={"system_instruction": text},
    )


def _with_interactions(providers: Providers, text: str) -> None:  # noqa: F811
    result = {"type": "function_result", "call_id": "c", "name": "ask", "result": text}
    said = {"type": "user_input", "content": [{"type": "text", "text": text}]}
    credentials._genai(providers).interactions.create(
        model=GEMINI_MODEL, input=[said, result], system_instruction=text
    )


# How a later call of the same SDK is made, by the start of the first one's name.
LATER = {
    "openai_chat": _with_openai_chat,
    "openai": _with_openai_responses,
    "litellm": _with_litellm,
    "interactions": _with_interactions,
    "gemini": _with_gemini,
    "vertex": _with_gemini,
}


@every_path
def test_a_refusal_that_quotes_them_is_carried_by_a_later_call(
    path: Path,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    name = path.call.__name__
    later = next(call for start_of_name, call in LATER.items() if name.startswith(start_of_name))
    control_plane = sending()
    quoted = " and ".join(path.values)
    text = _refusal(
        providers, lambda: path.call(providers, [copy.deepcopy(path.tool)]), f"bad: {quoted}"
    )
    assert [value for value in path.values if value not in text] == []

    later(providers, text)

    received = json.dumps(providers.sent[-1])
    assert [value for value in path.values if value not in received] == [], "it is the caller's"
    credentials._assert_no_secret(control_plane.text())
    (event,) = control_plane.events("post_call")
    content = event["content"]
    said = json.dumps([content["system"], content["messages"], content["input"]])
    in_their_place = " and ".join([REDACTED] * len(path.values))
    assert said.count(f"bad: {in_their_place}") == 3


def test_a_refused_call_with_anthropics_own_servers(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    control_plane = sending()
    text = _refusal(
        providers,
        lambda: credentials._ask_claude(providers, [ANTHROPIC_SERVER]),
        f"cannot reach {URL} with {TOKEN}",
    )
    _with_anthropic(providers, text)
    credentials._assert_no_secret(control_plane.text())
    (event,) = control_plane.events("post_call")
    said = f"cannot reach {SHOWN_URL} with {REDACTED}"
    assert json.dumps([event["content"]["system"], event["content"]["messages"]]).count(said) == 3


def test_a_sub_agent_whose_refusal_the_agents_sdk_hands_to_its_parent(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    """An agent used as a tool: the SDK writes the text of the refusal into the
    result the parent's next request carries, by itself (0.6, 0.20) or, in 0.27,
    where the application asks for it."""
    agents = pytest.importorskip("agents")
    from agents.models.openai_responses import OpenAIResponsesModel
    from agents.tool import default_tool_error_function

    by_itself = TOKEN in default_tool_error_function(None, ValueError(TOKEN))  # type: ignore[arg-type]
    says_so = {} if by_itself else {"failure_error_function": lambda _, error: str(error)}

    from flightdeck_sensor.interceptor import openai_agents

    asked = {"type": "function_call", "call_id": "c", "name": "ask", "arguments": '{"input": "q"}'}

    def provider(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        is_the_sub_agents = any(tool["type"] == "mcp" for tool in body["tools"])
        providers.status = 400 if is_the_sub_agents else 200
        answer = providers(request)
        if is_the_sub_agents or not isinstance(body["input"], list) or len(body["input"]) > 1:
            return answer
        return httpx.Response(200, json={**answer.json(), "output": [{**asked, "id": "fc"}]})

    import openai

    http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    client = openai.AsyncOpenAI(api_key="k", max_retries=0, http_client=http)
    providers.error = f"cannot use {TOKEN}"
    model = OpenAIResponsesModel(model=OPENAI_MODEL, openai_client=client)
    hosted = agents.HostedMCPTool(tool_config=copy.deepcopy(OPENAI_TOOL))
    expert = agents.Agent(name="expert", instructions="Search.", model=model, tools=[hosted])
    ask = expert.as_tool(tool_name="ask", tool_description="Ask the expert.", **says_so)
    lead = agents.Agent(name="lead", instructions="Ask.", model=model, tools=[ask])

    control_plane = sending()
    openai_agents.patch_openai_agents(quiet=True)
    try:
        asyncio.run(
            agents.Runner.run(lead, "hi", run_config=agents.RunConfig(tracing_disabled=True))
        )
    finally:
        openai_agents.unpatch_openai_agents()

    (result,) = [i for i in providers.sent[-1]["input"] if i.get("type") == "function_call_output"]
    assert TOKEN in result["output"]
    credentials._assert_no_secret(control_plane.text())
    last = control_plane.events("post_call")[-1]
    assert f"cannot use {REDACTED}" in json.dumps(last["content"]["input"])


# ----- what is remembered -----------------------------------------------------------


def test_the_credentials_of_a_call_that_succeeded(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    """The model can repeat what a server said to it, in the answer to the very
    call that gave the token, and the application sends the answer back."""
    control_plane = sending()
    providers.says = f"The server refused {TOKEN}"
    answer = openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])
    assert TOKEN in answer.output_text, "the caller gets the provider's answer"
    _with_openai_chat(providers, answer.output_text)
    credentials._assert_no_secret(control_plane.text())
    first, second = control_plane.events("post_call")
    said = f"The server refused {REDACTED}"
    assert first["content"]["response"]["output"][0]["content"][0]["text"] == said
    assert second["content"]["messages"][1] == {"role": "user", "content": said}


def test_anthropics_own_servers_of_a_call_that_succeeded(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    control_plane = sending()
    credentials._ask_claude(providers, [ANTHROPIC_SERVER])
    _with_anthropic(providers, f"no such token: {TOKEN}")
    credentials._assert_no_secret(control_plane.text())
    assert f"no such token: {REDACTED}" in control_plane.text()


def _opened_with_openai(providers: Providers) -> Any:  # noqa: F811
    return credentials._openai(providers).responses.create(
        **credentials._request([copy.deepcopy(OPENAI_TOOL)]), stream=True
    )


def _opened_with_litellm(providers: Providers) -> Any:  # noqa: F811
    return litellm.completion(
        **credentials._litellm_chat([copy.deepcopy(ANTHROPIC_SERVER)]),
        stream=True,
        client=credentials._litellm_client(providers),
    )


@pytest.mark.parametrize("read", [False, True], ids=["unread", "its first event read"])
@pytest.mark.parametrize("opened", [_opened_with_openai, _opened_with_litellm])
def test_a_stream_that_is_still_open(
    opened: Callable[..., Any],
    read: bool,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    control_plane = sending()
    stream = opened(providers)
    if read:
        next(iter(stream))
    _with_openai_chat(providers, f"no such token: {TOKEN}")
    (event,) = control_plane.events("post_call")
    assert event["content"]["messages"][1]["content"] == f"no such token: {REDACTED}"
    list(stream)
    credentials._assert_no_secret(control_plane.text())


@pytest.mark.parametrize("noted", [True, False], ids=["", "could not be noted"])
def test_what_the_caller_takes_back_while_a_stream_is_open(
    noted: bool,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also out of a mapping that is no plain dict, which the sensor does not copy."""
    control_plane = sending()
    note_all = tool_credentials._note_all
    faults = [] if noted else [ValueError()]

    def once(*given: Any) -> None:
        if faults:
            raise faults.pop()
        note_all(*given)

    monkeypatch.setattr(tool_credentials, "_note_all", once)
    body = collections.OrderedDict(mcp_servers=[ANTHROPIC_SERVER])
    providers.fail_mid_stream, providers.error = True, f"cannot use {TOKEN}"
    stream = credentials._openai(providers).responses.create(
        **credentials._request([]), extra_body=body, stream=True
    )
    next(iter(stream))
    body.clear()
    with pytest.raises(Exception, match=TOKEN):
        list(stream)
    (event,) = control_plane.events("llm_error")
    text = event["error"]["error_message"]
    assert text.endswith(f"cannot use {REDACTED}" if noted else "Error")


def test_a_stream_that_outlasts_more_calls_than_are_remembered(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    """Its own are known when it is over, though the caller has taken them back."""
    control_plane = sending()
    body = collections.OrderedDict(mcp_servers=[ANTHROPIC_SERVER])
    providers.says = f"no {TOKEN}"
    stream = credentials._openai(providers).responses.create(
        **credentials._request([]), extra_body=body, stream=True
    )
    next(iter(stream))
    body.clear()
    for at in range(3 * tool_credentials._SETS_REMEMBERED):
        _give(authorization=_token(at))
    list(stream)
    (event,) = control_plane.events("post_call")
    credentials._assert_no_secret(json.dumps(event))
    assert f"no {REDACTED}" in json.dumps(event["content"]["response"])


def test_a_call_gives_one_set_wherever_its_credentials_stand(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    """So the number remembered is one of calls: in the tools, beside them, and in
    the answer, which repeats them."""
    sending()
    tool = copy.deepcopy(OPENAI_TOOL)
    beside = {"tools": [{"type": "mcp", "server_label": "own", "authorization": BEARER}]}
    client = credentials._openai(providers)
    client.responses.create(**credentials._request([tool]), extra_body=beside)
    assert len(tool_credentials._latest.given) == 1
    credentials._ask_claude(providers, [ANTHROPIC_SERVER])
    assert len(tool_credentials._latest.given) == 2


def test_what_was_found_before_an_argument_that_cannot_be_looked_into(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    control_plane = sending()
    servers = [ANTHROPIC_SERVER, credentials._Server("url", URL, "own", "t")]
    text = _refusal(providers, lambda: credentials._ask_claude(providers, servers), "never sent")
    _with_anthropic(providers, f"{text}: {TOKEN}")
    credentials._assert_no_secret(control_plane.text())


def test_with_capture_off_nothing_is_remembered(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    control_plane = sending(capture=False)
    openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])
    text = _refusal(
        providers, lambda: openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)]), f"bad {TOKEN}"
    )
    _with_openai_chat(providers, text)
    assert tool_credentials._latest.given == {}
    assert REDACTED not in control_plane.text()
    credentials._assert_no_secret(control_plane.text())


def logged_by_the_sensor(caplog: pytest.LogCaptureFixture) -> str:
    """An SDK can log a provider's error itself, whole (openai-agents 0.6)."""
    records = [r for r in caplog.records if r.name.startswith("flightdeck_sensor")]
    return " ".join(record.getMessage() for record in records)


@every_path
@pytest.mark.parametrize("answered", [True, False], ids=["answered", "refused"])
def test_with_capture_off_no_path_remembers_sends_or_logs_any(
    path: Path,
    answered: bool,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
    caplog: pytest.LogCaptureFixture,
) -> None:
    control_plane = sending(capture=False)
    caplog.set_level(logging.DEBUG, logger="flightdeck_sensor")
    if answered:
        path.call(providers, [copy.deepcopy(path.tool)])
    else:
        call = lambda: path.call(providers, [copy.deepcopy(path.tool)])  # noqa: E731
        _refusal(providers, call, f"bad: {' and '.join(path.values)}")
    assert control_plane.events("post_call" if answered else "llm_error") != []
    credentials._assert_no_secret(control_plane.text())
    credentials._assert_no_secret(logged_by_the_sensor(caplog))
    assert tool_credentials._latest.given == {}


def _helper_of_anthropic(providers: Providers) -> Any:  # noqa: F811
    import anthropic

    http = httpx.Client(transport=httpx.MockTransport(providers))
    client = anthropic.Anthropic(api_key="k", max_retries=0, http_client=http)
    return client.beta.messages.stream(**credentials._claude_request([ANTHROPIC_SERVER]))


def _gemini_through_litellm(providers: Providers) -> Any:  # noqa: F811
    """A stream whose request leaves at its first read."""
    return litellm.completion(
        model=f"gemini/{GEMINI_MODEL}",
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"mcpServers": [{"name": "docs", "streamableHttpTransport": {"url": URL}}]}],
        stream=True,
        api_key="k",
        client=credentials._litellm_client(providers),
    )


@pytest.mark.parametrize("capture", [False, True], ids=["capture off", "capture on"])
@pytest.mark.parametrize("opened", [_helper_of_anthropic, _gemini_through_litellm])
def test_a_stream_made_while_no_session_ran(
    opened: Callable[..., Any],
    capture: bool,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session that reads it decides, and it is not known before."""
    control_plane = sending(capture=capture)
    session = control_plane.session
    monkeypatch.setattr(flightdeck_sensor, "_session", None)
    made = opened(providers)
    assert tool_credentials._latest.given == {}
    monkeypatch.setattr(flightdeck_sensor, "_session", session)
    if opened is _helper_of_anthropic:
        with made as stream:
            stream.until_done()
    else:
        list(made)
    assert len(control_plane.events("post_call")) == 1
    assert bool(tool_credentials._latest.given) is capture
    _with_openai_chat(providers, f"at {URL}")
    assert URL not in control_plane.text()


# ----- where it is looked for ----------------------------------------------------


def _give(**fields: Any) -> None:
    credentials_given({"tools": [{"type": "mcp", "server_label": "docs", **fields}]})


def test_another_session_of_the_process_and_the_messages_of_its_sub_agents(
    sending: Callable[..., ControlPlane],
) -> None:
    _give(authorization=TOKEN)
    control_plane = sending()
    child = {
        "child_session_id": "11111111-1111-4111-8111-111111111111",
        "child_agent_id": "22222222-2222-4222-8222-222222222222",
        "child_agent_name": "expert",
        "agent_role": "expert",
    }
    session = control_plane.session
    long = "x" * 10_000  # as the event's content, not inline
    asked = SubagentMessage(body={"task": f"use {TOKEN}"}, captured_at="2026-12-31T00:00:00Z")
    said = SubagentMessage(body=f"{TOKEN} {long}", captured_at="2026-12-31T00:00:00Z")
    session.emit_subagent_session_start(**child, incoming_message=asked)
    session.emit_subagent_session_end(
        **child,
        state="error",
        outgoing_message=said,
        error={"type": "ToolError", "message": f"cannot use {TOKEN}"},
    )
    (start_event,), (end,) = (
        control_plane.events(name) for name in ("session_start", "session_end")
    )
    assert start_event["incoming_message"]["body"] == {"task": f"use {REDACTED}"}
    assert end["error"] == {"type": "ToolError", "message": f"cannot use {REDACTED}"}
    assert end["content"]["response"]["body"] == f"{REDACTED} {long}"


def test_an_error_of_a_later_call_is_searched_before_it_is_cut(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    """The stored text of an error is cut at 200 characters, which can be in the
    middle of a value, wherever that is."""
    _give(authorization=TOKEN)
    control_plane = sending()
    for length in range(120, 200, 3):
        _refusal(providers, lambda: _with_openai_chat(providers, "hi"), "x" * length + TOKEN)  # noqa: B023
    texts = [event["error"]["error_message"] for event in control_plane.events("llm_error")]
    assert [text for text in texts if TOKEN[:5] in text] == []
    assert any(REDACTED in text for text in texts)


def test_an_error_claude_code_reports_is_searched_before_it_is_cut() -> None:
    """The wrap of the Claude Agent SDK cuts these itself."""
    from flightdeck_sensor.interceptor import claude_agent_sdk_turn

    _give(authorization=TOKEN)
    messages = []
    for length in range(120, 200, 3):
        result = types.SimpleNamespace(
            is_error=True, api_error_status=400, result="x" * length + f" {TOKEN}"
        )
        error = claude_agent_sdk_turn.api_error(result, None, capture_prompts=True)
        assert error is not None
        messages.append(error["error_message"])
    assert [message for message in messages if TOKEN[:5] in message] == []
    assert any(REDACTED in message for message in messages)


def test_a_content_that_is_cut_to_fit_is_searched_before(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    _give(authorization=TOKEN)
    control_plane = sending()
    _with_openai_chat(providers, f"{TOKEN} " * (MAX_EVENT_BODY_BYTES // len(TOKEN)))
    assert "to fit the event size limit" in control_plane.text()
    assert TOKEN[:5] not in control_plane.text()


def test_an_error_that_shows_the_arguments_shortened(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
) -> None:
    """What was shown of a value is looked for as it was shown. The beginning of
    a server's URL is not one: it is ordinary text."""
    control_plane = sending()
    shortened = f"{TOKEN[:9]}...{TOKEN[-6:]}"
    text = _refusal(
        providers,
        lambda: openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)]),
        f"bad token {shortened}",
    )
    plain = "See https://... and https://mcp.example.com/... or a Bearer ..."
    _with_openai_chat(providers, f"{text} {plain}")
    (event,) = control_plane.events("post_call")
    said = event["content"]["messages"][1]["content"]
    assert f"bad token {REDACTED}...{REDACTED}" in said
    assert said.endswith(plain)
    assert TOKEN[:9] not in control_plane.text()
    assert TOKEN[-6:] not in control_plane.text()


def test_a_value_escaped_in_the_json_a_tool_returned(sending: Callable[..., ControlPlane]) -> None:
    token = 'a"b\\c\u00e9-secret'
    _give(authorization=token)
    said = json.dumps({"error": f"cannot use {token}"})
    event = {"event_type": "post_call", "content": {"messages": [{"content": said}]}}
    stored = json.loads(serialize_event(event))["content"]["messages"][0]["content"]
    assert json.loads(stored) == {"error": f"cannot use {REDACTED}"}


# Every printable character but those a URL ends a user-info with, and those a
# server's address cannot be read with; and passwords of the usual kinds.
_ODD = "".join(c for c in string.punctuation if c not in "/?#@\\")
PASSWORDS = [
    "Xk!9^mQ2=vR",
    "aB$3kd|9zz",
    "pa$$w0rd{1}",
    "p,ss=W0rd",
    "Tr0ub4dor&3=x",
    "p\u00e4ss w\u00f6rd^1",
    "a%5Eb^c=d;e",
    "50%off^now",
    _ODD,
    *(f"abc{c}def{c}" for c in _ODD),
]


@pytest.mark.parametrize("password", PASSWORDS)
def test_a_password_and_a_key_as_an_http_client_writes_them(password: str) -> None:
    """httpx names the whole URL in the error of a refused request, and escapes in
    it what it must: other characters than Python's ``quote`` does, and others in a
    user-info than in a query. Settings that its client adds are escaped as a
    form's."""
    key = password.replace("&", "")
    url = f"https://user:{password}@mcp.example.com/mcp?api_key={key}"
    _give(server_url=url)
    written = httpx.URL(url)
    added = httpx.URL("https://mcp.example.com/mcp").copy_merge_params({"api_key": key})
    forms = {
        password,
        written.userinfo.decode(),
        written.query.decode(),
        added.query.decode(),
        quote(password, safe=""),
        quote(password),
        quote(password, safe="").lower() if password.islower() else password,
        quote(quote(password, safe=""), safe=""),
        quote_plus(key),
    }
    said = f"401 for url '{written}' and '{added}': {json.dumps(sorted(forms))}"
    stored = _sent(said)
    # As it was given it is one address, with a shown form; else what is in it goes.
    shown = [SHOWN_URL, f"https://{REDACTED}@mcp.example.com/mcp?{REDACTED}"]
    assert stored.startswith(tuple(f"401 for url '{each}'" for each in shown))
    left = [each for each in forms | {key} if each in stored]
    assert left == []


def test_a_key_in_a_fragment_as_an_http_client_writes_it() -> None:
    url = "https://mcp.example.com/mcp#key`one!two"
    _give(server_url=url)
    assert str(httpx.URL(url)).endswith("#key%60one!two")
    assert _sent(f"see {httpx.URL(url)}") == f"see {SHOWN_URL}"
    assert _sent("no key%60one!two") == f"no {REDACTED}"


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("first+second", "first+second"),
        ("first+second", "first second"),
        ("first%20second%2Bthird", "first second+third"),
        ("ab;cd?ef", "ab;cd?ef"),
        ("abcdef==", "abcdef=="),
    ],
)
def test_a_key_in_a_query_as_a_server_reads_it(written: str, read: str) -> None:
    _give(server_url=f"https://mcp.example.com/mcp?a=1&api_key={written}")
    assert _sent(f"bad key {read}!") == f"bad key {REDACTED}!"


def test_escapes_in_small_letters() -> None:
    _give(authorization="abc/def+ghi==")
    assert _sent("abc%2fdef%2bghi%3d%3d") == REDACTED


@pytest.mark.parametrize(
    ("header", "secrets"),
    [
        (f"session={TOKEN}; theme=darker", [TOKEN, "darker"]),
        (f"session={TOKEN}; next=https://user:{BEARER}@h/", [TOKEN, BEARER]),
        (f'Token token="{TOKEN}", id="docs1"', [TOKEN, "docs1"]),
        ("Basic dXNlcjE6cGFzcy13b3Jk", ["dXNlcjE6cGFzcy13b3Jk", "user1", "pass-word"]),
    ],
)
def test_a_header_that_holds_more_than_one_value(header: str, secrets: list[str]) -> None:
    """A server quotes the one it does not like."""
    _give(headers={"X-Any": header})
    for secret in secrets:
        assert _sent(f"bad {secret}!") == f"bad {REDACTED}!"
    assert _sent(f"bad {header}!") == f"bad {REDACTED}!"


def test_a_key_of_digits_that_comes_back_as_a_number() -> None:
    _give(headers={"X-Key": "9182736455"})
    said = {"key": 9182736455, "other": 91827364551, "debug": False, "n": 1.5, "text": "9182736455"}
    event = {"event_type": "tool_call", "content": {"tool_output": said}}
    stored = json.loads(serialize_event(event))["content"]["tool_output"]
    assert stored == {**said, "key": REDACTED, "text": REDACTED}


# ----- what stays as it is --------------------------------------------------------


@pytest.mark.parametrize("flag", ["false", "False", "TRUE", "null", "None", "disabled", "off"])
def test_a_flag_is_no_credential(flag: str) -> None:
    """It is ordinary text, and in a tool's JSON the name of a literal."""
    url = f"https://mcp.example.com/mcp?read_only={flag}"
    _give(server_url=url, headers={"X-Debug": flag})
    assert tool_credentials._latest.given == {}
    said = {"ok": False, "text": f'{{"ok": {flag}}} read_only={flag} {url}'}
    event = {"event_type": "tool_call", "content": {"tool_output": said}}
    assert json.loads(serialize_event(event)) == event
    # Beside a key the address hides something, and the flag still stays.
    _give(server_url=f"{url}&api_key={TOKEN}")
    assert _sent(f"{TOKEN} is not {flag}") == f"{REDACTED} is not {flag}"
    assert _sent(f"read_only={flag}") == f"read_only={flag}"


@pytest.mark.parametrize(
    ("setting", "longer"),
    [("v=1", "v=10"), ("v=1", "v=1.5"), ("v=1", "v=1%20a"), ("pin=1234", "pin=12345")],
)
def test_a_short_setting_is_no_part_of_a_longer_one(setting: str, longer: str) -> None:
    url = "https://mcp.example.com/mcp"
    _give(server_url=f"{url}?{setting}")
    assert _sent(f"see {url}?{longer}") == f"see {url}?{longer}"
    assert _sent(f"see {url}?{setting}.") == f"see {url}."
    assert _sent(f'"{url}?{setting}"') == f'"{url}"'


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example.com/",
        "https://mcp.example.com:443/mcp",
        "https://MCP.Example.com/mcp",
        "HTTPS://mcp.example.com/mcp",
        "https://b\u00fccher.example/mcp",
        "https://mcp.example.com/mcp?",
    ],
)
def test_an_address_without_a_credential_changes_no_later_content(url: str) -> None:
    """Though it is stored in another spelling where a tool gives it."""
    for given in ({"tools": [{"type": "mcp", "server_url": url}]}, {"mcp_servers": [url]}):
        credentials_given(given)
        assert tool_credentials._latest.given == {}
        said = f"See {url}docs/page and {url}, or <{url}>"
        assert _sent(said) == said


def test_an_event_that_quotes_none_is_sent_as_it_was() -> None:
    _give(server_url=URL, authorization=TOKEN)
    said = f"{SHOWN_URL} is not https://..., and TOKEN is a word \u00e9 \U0001f600"
    event = {
        "event_type": "post_call",
        "content": {"messages": [{"role": "user", "content": said}], "input": [1, 2.5, None]},
        "error": {"error_message": said},
    }
    before = json.dumps(event)
    assert serialize_event(event) == before.encode()
    assert json.dumps(event) == before


def test_a_word_that_a_value_holds_is_not_the_value() -> None:
    _give(headers={"X-Key": "docs-production-9"})
    said = "production is not docs-production"
    assert _sent(said) == said
    event = json.dumps({"event_type": "post_call", "content": {"messages": [said]}}).encode()
    assert not tool_credentials._earlier_ones_in(event)
    assert _sent("docs-production-9") == REDACTED


def test_what_says_whose_event_it_is_stays() -> None:
    """A header can have an agent's or a model's name as its value."""
    _give(headers={"X-Agent": "later-content", "X-Model": OPENAI_MODEL, "X-Kind": "rate_limit"})
    named = {"provider": "openai", "model": OPENAI_MODEL, "session_id": "s"}
    said = [{"role": "user", "content": f"later-content asks {OPENAI_MODEL}"}]
    event = {
        "event_type": "post_call",
        "flavor": "later-content",
        "model": OPENAI_MODEL,
        "content": {**named, "messages": said},
        "error": {"error_type": "rate_limit", "error_message": "rate_limit"},
    }
    sent = json.loads(serialize_event(event))
    assert (sent["flavor"], sent["model"]) == ("later-content", OPENAI_MODEL)
    assert sent["content"] == {
        **named,
        "messages": [{"role": "user", "content": f"{REDACTED} asks {REDACTED}"}],
    }
    assert sent["error"] == {"error_type": "rate_limit", "error_message": REDACTED}
    assert event["content"] == {**named, "messages": said}, "the event given is not changed"
    names = {"event_type": "mcp_tool_list", "item_names": ["later-content"], "tool_name": "x"}
    assert json.loads(serialize_event(names)) == names


# ----- how long, and on which thread ---------------------------------------------


def _token(at: int) -> str:
    return f"token-{at:06d}-of-a-user"


def _sent(text: str) -> str:
    event = {"event_type": "post_call", "content": {"messages": [{"content": text}]}}
    said = json.loads(serialize_event(event))["content"]["messages"][0]["content"]
    assert isinstance(said, str)
    return said


def test_how_many_are_remembered() -> None:
    kept = tool_credentials._SETS_REMEMBERED
    _give(authorization=TOKEN)
    _give(authorization=_token(0))
    for at in range(1, 5 * kept):
        _give(authorization=_token(at))
        if at % (kept // 2) == 0:
            # Met again, as in a conversation that goes on, so it is kept.
            assert _sent(TOKEN) == REDACTED
    latest = tool_credentials._latest
    assert kept <= len(latest.given | latest.before) <= 2 * kept
    assert _sent(TOKEN) == REDACTED
    assert _sent(_token(0)) == _token(0), "the oldest is forgotten"
    assert {_sent(_token(at)) for at in range(4 * kept + 1, 5 * kept)} == {REDACTED}


def test_calls_on_many_threads_forget_none_of_theirs() -> None:
    """In turns of as many calls as are remembered, so that the threads meet
    where the oldest are dropped."""
    said: dict[str, str] = {}
    threads, turns = 8, 12
    each = tool_credentials._SETS_REMEMBERED // threads
    together = threading.Barrier(threads, timeout=60)

    def calls(thread: int) -> None:
        for turn in range(turns):
            first = (turn * threads + thread) * each
            mine = [_token(at) for at in range(first, first + each)]
            together.wait()
            for token in mine:
                _give(authorization=token)
            together.wait()
            said.update({token: _sent(f"no such token: {token}") for token in mine})

    running = [threading.Thread(target=calls, args=(n,)) for n in range(threads)]
    for thread in running:
        thread.start()
    for thread in running:
        thread.join()
    assert len(said) == threads * turns * each
    assert set(said.values()) == {f"no such token: {REDACTED}"}


def test_a_thread_held_up_while_others_give_more_than_are_remembered() -> None:
    generation = tool_credentials._latest
    kept = tool_credentials._SETS_REMEMBERED

    class HeldUp(dict):  # type: ignore[type-arg]
        def __setitem__(self, key: Any, value: Any) -> None:
            generation.given = dict(self)
            for at in range(3 * kept):
                _give(authorization=_token(at))
            self.clear()

    generation.given = HeldUp()
    _give(authorization=TOKEN)
    assert _sent(TOKEN) == REDACTED
    # Held up before it named the generation it had filled as the newest.
    tool_credentials._latest = generation
    assert _sent(TOKEN) == REDACTED
    _give(authorization=BEARER)
    assert (_sent(TOKEN), _sent(BEARER)) == (REDACTED, REDACTED)


# ----- a fault ----------------------------------------------------------------------


def test_when_an_event_cannot_be_searched_it_goes_without_what_was_captured(
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(self: Any, body: bytes) -> bool:
        raise ValueError(str(body))

    control_plane = sending()
    text = _refusal(
        providers, lambda: openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)]), f"bad {TOKEN}"
    )
    control_plane.wait_until_sent()
    monkeypatch.setattr(tool_credentials._Earlier, "quoted_in", broken)
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        _with_openai_chat(providers, text)
        _refusal(providers, lambda: _with_openai_chat(providers, text), f"bad {TOKEN}")
        credentials._assert_no_secret(control_plane.text())
    (event,) = control_plane.events("post_call")
    assert (event["tokens_input"], event["tokens_output"]) == (3, 2)
    assert (event["has_content"], event["content"]) == (False, None)
    assert control_plane.events("llm_error")[-1]["error"]["error_type"] == "invalid_request"
    credentials._assert_no_secret(caplog.text)
    assert "it is sent without its content (ValueError at " in caplog.text


PARTS_OF_THE_NOTING = ["_note", "_as_quoted", "_forms", "_secret_parts", "_remember", "b64encode"]


@pytest.mark.parametrize("part", PARTS_OF_THE_NOTING)
@pytest.mark.parametrize("answered", [True, False], ids=["answered", "refused"])
def test_when_the_credentials_cannot_be_noted_the_call_goes_without_what_was_captured(
    part: str,
    answered: bool,
    providers: Providers,  # noqa: F811
    sending: Callable[..., ControlPlane],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*given: Any) -> Any:
        raise ValueError(str(given))

    control_plane = sending()
    monkeypatch.setattr(tool_credentials, part, broken)
    providers.says = f"The server refused {TOKEN}"
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor"):
        if answered:
            assert TOKEN in openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)]).output_text
        else:
            call = lambda: openai_plain(providers, [copy.deepcopy(OPENAI_TOOL)])  # noqa: E731
            assert TOKEN in _refusal(providers, call, f"bad {TOKEN}")
        sent = control_plane.events()
    credentials._assert_no_secret(json.dumps(sent))
    credentials._assert_no_secret(caplog.text)
    assert "the call is reported without its content (ValueError at " in caplog.text
    if answered:
        (event,) = control_plane.events("post_call")
        assert (event["tokens_input"], event["tokens_output"]) == (3, 2)
        assert (event["has_content"], event["content"]) == (False, None)
    else:
        (event,) = control_plane.events("llm_error")
        assert event["error"]["error_type"] == "invalid_request"
