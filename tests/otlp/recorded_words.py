"""The texts that stay in the recordings of each program (content_rule.py has
the rule). GitHub Copilot's are in tests/agents/copilot_contract.py.

What a scenario types is not listed: it stands in its manifest. A test that
needs another text, or a mapping that starts to read another fixed word of a
program, adds it here with its reason and records the scenario again: a text
that was left out does not come back.

Standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any

try:
    from .content_rule import (
        DROPPED,
        MODEL,
        OUTPUT,
        PROMPT,
        SYSTEM,
        Kept,
        Reducer,
        Words,
    )
except ImportError:
    # The recorders run as scripts, with this directory on the path.
    from content_rule import (
        DROPPED,
        MODEL,
        OUTPUT,
        PROMPT,
        SYSTEM,
        Kept,
        Reducer,
        Words,
    )

Record = dict[str, Any]

# How a manifest names the model of tests/agents/stub_model.py.
STUB = "stub model"
# What the hooks of a recording answer. A mapping has to know a refusal of
# ours when the agent says it back.
REFUSED = "Flightdeck: refused for the recording"
STOPPED = "Flightdeck: stopped for the recording"
STUB_ERROR = "stub error text"

# ----------------------------------------------------------------------------
# Claude Code, over OpenTelemetry. Every scenario runs against Anthropic.
# ----------------------------------------------------------------------------

CLAUDE_CODE = Words(
    "Claude Code",
    # The commands its prompts give between backquotes, the text for a tool
    # and the words for an answer.
    asked=frozenset(
        {
            "hi",
            "started",
            "done",
            # What Claude Code sends for an answer that is not logged.
            "<REDACTED>",
            "echo recorded",
            "ls fd-otlp-missing",
            "ls /fd-otlp-missing",
            "mkdir made-here",
            "mkdir made-by-child",
            "echo from-child",
            "echo first-run",
            "echo second-run",
            "sleep 8 && echo bg-done",
            "sleep 12",
        }
    ),
    kept=(
        Kept(
            r"\A<task-notification>\n<task-id>\w+</task-id>",
            "says which sub-agent the parent is told of: `subagent-wake-json` "
            "is judged by it",
        ),
        Kept(
            r"\Amodel: claude-fd-does-not-exist\Z",
            "Anthropic's answer to the model the scenario names; it says nothing "
            "but that name",
        ),
    ),
    fields={
        "prompt_text": PROMPT,
        "user_prompt": PROMPT,
        "response": MODEL,
        "tool_parameters": MODEL,
        "full_command": MODEL,
    },
)

# ----------------------------------------------------------------------------
# Codex
# ----------------------------------------------------------------------------

THREE_LINES = "first line\nsecond line\nthird line\n"
STREAM_ERROR = "stub failed text"
OLD_HOOK = "flightdeck agent-hook"
OLD_HOOK_GUARDED = f"{OLD_HOOK} 2>/dev/null || exit 0"

CODEX = Words(
    "Codex",
    ours=frozenset(
        {
            THREE_LINES.strip(),
            REFUSED,
            STUB_ERROR,
            STREAM_ERROR,
            OLD_HOOK,
            OLD_HOOK_GUARDED,
        }
    ),
    inside=frozenset({THREE_LINES.strip(), REFUSED}),
    asked=frozenset(
        {
            "cat three.txt",
            "second line",
            "one",
            "two",
            "three",
            "ok",
            "done",
            # The whole task of the sub-agent, as the prompt gives it.
            "Reply with the single word ok.",
        }
    ),
    kept=(
        Kept(
            r"\A(?:Chunk ID: \w+\n)?(?:Script completed\n)?Wall time:? [\d.]+ seconds\n"
            r"(?:Process exited with code \d+\nOriginal token count: \d+\n)?Output:(?=\n)",
            "the numbers Codex puts before what a tool returned, its exit "
            "status among them",
        ),
        Kept(
            r"\Ahttp \d{3}\Z",
            "how Codex names a refused request: the status, a number",
        ),
        Kept(
            r"\Astream disconnected before completion:",
            "how Codex names an answer that broke off, for which it has no status",
        ),
        Kept(
            r"\AThe model `gpt-no-such-model` does not exist or you do not "
            r"have access to it\.\Z",
            "OpenAI's answer to the model the scenario names. Over its "
            "WebSocket Codex gives no status, so the text alone says which "
            "error it is, and record_codex.py judges the scenario by it",
        ),
    ),
    fields={"response": MODEL, "last_assistant_message": MODEL},
)

# ----------------------------------------------------------------------------
# Gemini CLI
# ----------------------------------------------------------------------------

GEMINI_NOTE = "alpha line\nbravo line\ncharlie line\n"
OVERLOADED = "The model is overloaded."
_NTH = ("first", "second", "third", "fourth")

GEMINI_CLI = Words(
    "Gemini CLI",
    ours=frozenset(
        {
            GEMINI_NOTE.strip(),
            REFUSED,
            STOPPED,
            OVERLOADED,
            # Typed in a terminal, so in no command of a manifest.
            *(f"{n} prompt" for n in _NTH),
        }
    ),
    inside=frozenset({GEMINI_NOTE.strip(), "bravo line", REFUSED, STOPPED}),
    stub=frozenset(
        {
            *(f"answer {n}" for n in ("one", "two", "three", "four")),
            "Read note.txt",
            "touch made-by-the-model",
        }
    ),
    asked=frozenset({"bravo line", "hello"}),
    kept=(
        Kept(
            r"\A(?:Tool execution blocked|Agent execution stopped by hook):"
            r"(?= Flightdeck: )",
            "stands before a refusal of ours: a reader knows the refusal by "
            "the whole beginning",
        ),
        Kept(
            r"\A(?:API (?:request to|response from|error for)|GenAI operation"
            r"|Model routing decision|CLI configuration loaded|Switching to grep"
            r"|Startup stats:|User prompt\. Length:|File operation:|Hook call"
            r"|Tool call:|Approval mode|Agent line-reader|Slash command:)"
            r"[\w ./:,-]{0,119}\Z",
            "the body of a log record: its own names and numbers once more, "
            "in one line",
        ),
    ),
    fields={
        "response_text": MODEL,
        "function_args": MODEL,
        "submittedOutput": MODEL,
        "functionResponse": OUTPUT,
        "functionCall": MODEL,
    },
)

# ----------------------------------------------------------------------------
# OpenCode
# ----------------------------------------------------------------------------

NOTES = "alpha line one\nbeta line two\ngamma line three\n"


def echo_twice(namespace: str) -> str:
    """What the stub model runs in OpenCode's ``execute``: two calls of an
    MCP tool at once."""
    return (
        f'const [a, b] = await Promise.all([tools["{namespace}"].echo({{ text: "one" }}), '
        f'tools["{namespace}"].echo({{ text: "two" }})]);\nreturn [a, b];'
    )


OPENCODE = Words(
    "OpenCode",
    ours=frozenset({NOTES.strip(), *NOTES.splitlines(), REFUSED, STOPPED, STUB_ERROR}),
    inside=frozenset({*NOTES.splitlines(), REFUSED, STOPPED}),
    stub=frozenset(
        {
            echo_twice("demo_srv"),
            "A stub title",
            "start end",
            "inner started",
            "inner done",
            "outer done",
            "started again",
            "## Objective\n- Say ok",
            # What it asks a sub-agent, and calls that.
            "Reply with ok",
            "Reply with the single word ok",
            "The outer task",
            "The inner task",
            "The first task",
            "The held task",
            "Say it again",
            "say it again",
            "say ok",
        }
    ),
    # The first arrives in two pieces.
    asked=frozenset({"beta line two", "beta", "line two", "391", "ok", "done"}),
    kept=(
        Kept(
            r"\AYou are a subagent spawned by another session\.(?=\n)",
            "stands before the prompt of every sub-agent; the plugin sends "
            "both as the prompt",
        ),
        Kept(
            r'<subagent sessionID="\w+" state="\w+">|</subagent>',
            "a sub-agent's answer as its parent gets it",
        ),
        Kept(
            r'<background-result kind="\w+" sessionID="\w+" state="\w+"'
            r'(?: description="say (?:ok|it again)">)?|</background-result>',
            "the same for a sub-agent that worked in the background",
        ),
        Kept(
            r"\AThe subagent is working in the background \(sessionID: \w+\)\.",
            "the answer a parent gets at once: it names the sub-agent's session",
        ),
        Kept(
            r"\ANew session - [\d:.TZ-]+\Z",
            "OpenCode 1's title for a session until a model has written one",
        ),
        Kept(
            r" \(@\w+ subagent\)\Z",
            "the end of the title OpenCode 1 gives a sub-agent's session",
        ),
    ),
    fields={
        # By the name of the record.
        "message.part.delta": MODEL,
        "session.text.delta": MODEL,
        "session.text.ended": MODEL,
        "session.reasoning.delta": MODEL,
        "session.reasoning.ended": MODEL,
        "session.compaction.delta": MODEL,
        "session.compaction.ended": MODEL,
        "session.tool.input.delta": MODEL,
        "session.tool.input.ended": MODEL,
        "session.renamed": MODEL,
        "session.get": MODEL,
        "session.inbox.enqueued": PROMPT,
        "session.instructions.updated": SYSTEM,
        # By the name of the field.
        "system": SYSTEM,
        "input": MODEL,
        "result": OUTPUT,
        "content": OUTPUT,
    },
)
# The file of a scenario that holds the records.
OPENCODE_RECORDS = "records.jsonl"
# The hooks of a call that OpenCode is about to make.
_CALL_HOOKS = {f"session.{h}" for h in ("context", "compaction", "generate", "title")}


def opencode_record(record: Record, reducer: Reducer) -> Record:
    """A record of the recorder plugin, reduced. Of a call that is about to
    be made the plugin under test reads who makes it and the system prompt:
    its texts become placeholders, of the tools the names stay, and of the
    history that there is one."""
    data = record["data"]
    if "event" in data and record["name"] in _CALL_HOOKS:
        event = dict(data["event"])
        if event.get("system"):
            event["system"] = [
                {"type": "text", "text": part["text"]} for part in event["system"]
            ]
        if event.get("tools"):
            event["tools"] = {name: {} for name in event["tools"]}
        if event.get("messages"):
            event["messages"] = [DROPPED]
        data = {**data, "event": event}
    return {**record, "data": reducer.tree(data, (record["name"],))}


# ----------------------------------------------------------------------------
# The agent frameworks (tests/otlp/genai). They are no coding agents: what runs
# is a small program of ours, so the instructions, the tools and what the tools
# are for are ours too. The rule asks nothing of them. This is what they hold
# beside that, so that a new recording cannot bring in anything else unseen.
# ----------------------------------------------------------------------------

_GUIDELINE = "answer in plain words, keep replies short, and never invent facts."

FRAMEWORK = Words(
    "framework",
    ours=frozenset(
        {
            "What is the weather in Paris? Use the tool, then answer in one short sentence.",
            "What is the weather in Paris? Answer in one short sentence.",
            "Look up order 42 with the tool and report the result in one sentence.",
            "Ask the weather agent for the weather in Paris, then answer in one short sentence.",
            "Look up the weather in Paris and order 42, both at once, then answer in one short sentence.",
            "Reply with one word.",
            "Reply with the word ready.",
            "Answer weather questions with the get_weather tool.",
            "Answer order questions with the lookup_order tool.",
            "Answer questions with the tools.",
            "Delegate weather questions to the weather_agent tool.",
            "Delegate weather questions to the weather agent with the ask_weather_agent tool.",
            "Transfer weather questions to weather_agent.",
            "Answers weather questions.",
            "Ask the weather agent a question.",
            "The current weather in a city.",
            "The city to look up.",
            "Look up an order by its id.",
            "The order id.",
            "Paris: sunny, 21 C",
            "order 42 not found",
        }
    ),
    inside=frozenset({"order 42 not found"}),
    kept=(
        Kept(
            rf"\AFollow these guidelines\.(?:\nGuideline \d+: {re.escape(_GUIDELINE)})+",
            "ours: long enough for a provider's prompt cache",
        ),
        # What the models answered, and asked the second agent: one sentence
        # to a question of ours, with nothing of a person or a program in it.
        Kept(
            r"\A(?:The (?:current )?weather in Paris|Paris|It is|It's)"
            r"(?: is)?(?: currently| today)?(?: is)?(?: has)?[ *]*sunny[ \w*.,°()~'!-]{0,80}\s*\Z"
            r"|\A(?:What is|What's) the (?:current )?weather(?: like)? in Paris(?: today)?\?\Z"
            r"|\A(?:current )?weather in Paris\Z"
            r"|\AOrder 42 was not found\.\s*\Z"
            r"|\AIt seems there was an (?:issue|error)[ \w.]{0,100}\Z",
            "a model's one sentence",
        ),
        # The frameworks' own words, each by its beginning and its length.
        Kept(
            r'You are an agent\. Your internal name is "\w+"\.'
            r'(?: The description about you is "Answers weather questions\."\.)?',
            "Google ADK, behind every instruction",
        ),
        Kept(
            r"(?s:You have a list of other agents to transfer to:.{490,630}\Z)",
            "Google ADK, behind the instruction of an agent that can hand over",
        ),
        Kept(
            r"\A(?s:Transfer the query to another agent\..{191}\Z)",
            "Google ADK, what its tool transfer_to_agent is for",
        ),
        Kept(
            r"\A(?s:For context: below is a transcript of what another agent did.{349}\Z)",
            "Google ADK, before what another agent did",
        ),
        Kept(
            r"\A\[triage_agent\] [ `\w]{1,60}:\n<<<BEGIN_QUOTED_AGENT_CONTENT>>>\n"
            r"[^\n]{1,60}\n<<<END_QUOTED_AGENT_CONTENT>>>\Z",
            "Google ADK, what another agent did",
        ),
        Kept(
            r"\A(?s:Mid-conversation system messages arrive inside user turns.{252}\Z)",
            "Pydantic AI 2.64.0, in its `cache` run",
        ),
        Kept(
            r"\AResponseFunctionToolCall\([^\n]{1,320}\)\Z",
            "the OpenAI Agents instrumentation: a tool call as Python prints it",
        ),
        Kept(
            r"\A(?:running tool: \w+|\w+ run|OpenAI Agents? instrumentation"
            r"|OpenAI Agent|Agent Name|Order Id|<not specified>|\(merged tools\))\Z"
            r"|\AThe input to send to the agent tool\.\Z",
            "names of spans, agents and parameters",
        ),
        Kept(
            r"\A[^\n]{0,160}\b(?:gpt|claude)-fd-does-not-exist\b[^\n]{0,160}\Z"
            r"|\AAn error occurred while running the tool\.(?: Please try again\.)?\Z"
            r"|\AError running tool \(non-fatal\): [^\n]{1,120}\Z",
            "a provider's or a framework's error, in one line",
        ),
        Kept(
            r"\A(?s:Traceback \(most recent call last\):\n  File .*\Z)",
            "where in the packages an error was raised",
        ),
    ),
    # Fixed words may stand in these, as in any other text of a framework.
    fields=dict.fromkeys(
        (
            "gen_ai.system_instructions",
            "gen_ai.tool.definitions",
            "gen_ai.tool.description",
        ),
        "framework text",
    ),
)

# ----------------------------------------------------------------------------

# By the name an agent has in a manifest.
AGENTS = {
    "claude-code": CLAUDE_CODE,
    "codex": CODEX,
    "gemini-cli": GEMINI_CLI,
    "opencode": OPENCODE,
}


def _texts(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, (list, dict)):
        for value in node.values() if isinstance(node, dict) else node:
            yield from _texts(value)


def reducer_of(words: Words, manifest: Mapping[str, Any]) -> Reducer:
    """The reducer for the scenario of ``manifest``, whose commands and acts
    say what it typed and did."""
    typed = {t for key in ("commands", "acts") for t in _texts(manifest.get(key))}
    return Reducer(
        replace(words, ours=words.ours | typed),
        scripted=manifest.get("provider") == STUB,
    )
