"""Record GitHub Copilot CLI: its OpenTelemetry export, what its hooks read,
and the log it writes of a session.

    python tests/agents/record_copilot.py --copilot <program> [scenario ...]

``--copilot`` is the program of the version to record, installed into a
folder of its own:

    npm install --prefix ~/.cache/fd-copilot --ignore-scripts @github/copilot-linux-x64@<version>
    # then --copilot ~/.cache/fd-copilot/node_modules/@github/copilot-linux-x64/copilot

Each scenario runs the real Copilot CLI in the agent sandbox (sandbox.py)
with a throwaway home, offline, without a GitHub account, and with hooks
that only write down what they read (record_hook.py). What it leaves is
scrubbed and written:

- to ``tests/fixtures/otlp/copilot-<version>/<scenario>/``, for a scenario
  that exports OpenTelemetry, the requests and what each hook read
  (``hooks/``)
- to ``<folder>/copilot-<version>/<scenario>/`` with ``--session-logs
  <folder>``, for every other scenario, the log
  (``session-state/<session>/events.jsonl`` and its archives) and what each
  hook read. The log is a transcript and is not committed, so the folder has
  to be outside any git checkout. Without the option these scenarios are not
  recorded

The manifest has the number of log records on the disk when each hook
started (``watched``) and the token counts of the log and of Copilot itself
(``tokens``), against which a mapping of either kind can be checked.

Without names it records every scenario of that version (``SCENARIOS``) that
it has a place for. An old recording stays until the new one is written.

The scenarios with a ``provider`` make a few short model calls with
``OPENAI_API_KEY`` or ``ANTHROPIC_API_KEY``, which only the Copilot process
gets. The others run against stub_model.py and need no key (``--stub-only``
records just those). Some drive the CLI in a pseudo-terminal, as a person
does. ``--bwrap`` is for the one that turns Copilot's command sandbox on: a
folder with ``usr/bin/bwrap`` and ``usr/bin/slirp4netns``, for a machine
that has not installed them. Run it by hand, never in CI.

A scenario states what its recording must show and is not written when the
run did not show it. A model does not always do as asked: run it again.

Needs ``opentelemetry-proto`` and ``mcp``: the environment of the sensor's
dev dependencies has both. Linux and macOS.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# This file is run as a script; its neighbours and tests/otlp are not on
# the path then.
sys.path[:0] = [
    str(Path(__file__).resolve().parents[1]),
    str(Path(__file__).resolve().parents[1] / "otlp"),
]
from agents.probe_hook import BEATS, REACH  # noqa: E402
from agents.record_hook import ANSWERS, read_hooks  # noqa: E402
from agents.sandbox import Sandbox  # noqa: E402
from agents.stub_model import (  # noqa: E402
    Answer,
    Reply,
    StubModel,
    chat_calls,
    chat_message,
    http_error,
)
from agents.terminal import Terminal  # noqa: E402
from fixture_checks import FIXTURES  # noqa: E402
from recorder import (  # noqa: E402
    ATTRIBUTES_HEADER,
    REPO,
    SIGNALS,
    Recorder,
    scrubber,
    without_blobs,
    without_provider_ids,
    write_scenario,
)

HERE = Path(__file__).resolve().parent
MCP_SERVER = REPO / "playground/_mcp_reference_server.py"
# Outside the home: Copilot reads agent definitions in every folder above
# the one it works in, and a developer's ~/.claude/agents is one of them.
BASE = Path(tempfile.gettempdir()) / "flightdeck-copilot-sandbox"
# What it would find there.
_READ_ABOVE = (".claude", ".github", ".copilot", ".agents", "AGENTS.md", "CLAUDE.md")

# The newest release, and the oldest one whose hooks and log Flightdeck reads.
NEWEST, OLDEST = "1.0.129", "1.0.116"
BOTH = (NEWEST, OLDEST)
# The cheapest models that show what is recorded with a provider.
PROVIDERS = {
    "openai": {
        "COPILOT_PROVIDER_BASE_URL": "https://api.openai.com/v1",
        "COPILOT_PROVIDER_WIRE_API": "responses",
        "COPILOT_MODEL": "gpt-5.4-mini",
    },
    "anthropic": {
        "COPILOT_PROVIDER_TYPE": "anthropic",
        "COPILOT_PROVIDER_BASE_URL": "https://api.anthropic.com",
        "COPILOT_MODEL": "claude-haiku-4-5",
    },
}
KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
STUB_KEY = "not-a-key"
# A run is a few short model turns; this bounds a stuck one.
RUN_TIMEOUT_SECS = 180.0
VERSION_TIMEOUT_SECS = 60.0
# Copilot exports when a turn is over and once more at its end.
QUIET_SECS = 2.0
QUIET_DEADLINE_SECS = 15.0
# How long the detached process may take to be seen after Copilot's end.
BEAT_LIMIT_SECS = 3.0
POLL_SECS = 0.05
# As the connector writes it for a hook that only reports.
HOOK_TIMEOUT_SECS = 10
# What the recorded addresses are replaced by.
RECORDED_STUB = "http://127.0.0.1:8080"
RECORDED_ENDPOINT = "http://127.0.0.1:4318"
TOKEN = "tok_dev"

# Every event a hook file can name; ``preMcpToolCall`` is in no documentation.
EVENTS = (
    "sessionStart",
    "sessionEnd",
    "userPromptSubmitted",
    "userPromptTransformed",
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
    "agentStop",
    "subagentStart",
    "subagentStop",
    "errorOccurred",
    "preCompact",
    "permissionRequest",
    "notification",
    "preMcpToolCall",
)
# The ones Flightdeck's connector registers.
CONNECTED = (
    "sessionStart",
    "userPromptSubmitted",
    "preToolUse",
    "agentStop",
    "sessionEnd",
)

# Keys whose value only the provider can read. It can hold an account's id.
_OPAQUE = {"reasoningOpaque", "encryptedContent", "encrypted_content", "signature"}
OPAQUE = "[opaque]"
# The same inside a JSON text, where the quotes are escaped.
_OPAQUE_IN_TEXT = re.compile(
    rf'((?:{"|".join(sorted(_OPAQUE))})[\\]*"\s*:\s*[\\]*")[^"\\]+'
)
# What Copilot exports for the name of an MCP server's tool without content:
# the hashes of the two names.
_HASHES = re.compile(r"[0-9a-f]{64}/[0-9a-f]{64}")
# Anthropic's ids of a request and an answer. OpenAI's are recorder.py's.
_ANTHROPIC_ID = re.compile(r"\b(req|msg)_01[A-Za-z0-9]{20,}\b")
# Texts of GitHub's that Copilot puts in a session, and a provider's model's
# own words: no part of what is tested, so a log is kept without them.
_INJECTED = {"system.message", "instruction.update", "system.notification"}
DROPPED = "[dropped by the recorder]"
# The same in an exported span: the system prompt, and what a tool is for,
# which for the tool that starts sub-agents describes those too.
_SYSTEM_INSTRUCTIONS = "gen_ai.system_instructions"
_TOOL_DESCRIPTION = "gen_ai.tool.description"
NO_INSTRUCTIONS = json.dumps(
    [{"type": "text", "content": DROPPED}], separators=(",", ":")
)
# A model's words in a span: the messages, and the arguments of its tools,
# of which a sub-agent's description is one.
_MESSAGES = {"gen_ai.input.messages", "gen_ai.output.messages"}
_ARGUMENTS = {
    "gen_ai.agent.description",
    "gen_ai.tool.call.arguments",
    "github.copilot.tool.parameters.command",
}
# And in what a hook reads.
_HOOK_ARGUMENTS = {"toolArgs", "toolInput", "arguments"}

NOTE = "alpha line\nbravo line\ncharlie line\n"
# In the arguments of the file tools, so that a test can show what must
# never be sent on.
PLANTED = "planted-file-body"
# What a model is asked for, and so the only words of one that are kept.
ANSWER = "bravo line"
READ = "Read note.txt with the bash tool, then reply with its second line only."

Record = dict[str, Any]


# -- what a run left -----------------------------------------------------------


@dataclass
class Seen:
    """What a scenario produced, before scrubbing. ``logs`` maps a session
    to its files, oldest first, and each to its records."""

    logs: dict[str, dict[str, list[Record]]]
    hooks: list[Record]
    runs: list[Record]
    requests: list[Record] = field(default_factory=list)
    detached: Record = field(default_factory=dict)

    def records(self, kind: str = "", session: str = "") -> list[Record]:
        """The records of one type as they were first written: a rotated
        log's copies (``checkpoint``) are left out."""
        return [
            r
            for name, files in self.logs.items()
            if session in ("", name)
            for records in files.values()
            for r in records
            if kind in ("", r["type"]) and not r.get("checkpoint")
        ]

    def data(self, kind: str, session: str = "") -> list[Record]:
        return [r["data"] for r in self.records(kind, session)]

    def hooked(self, event: str) -> list[Record]:
        return [json.loads(h["body"]) for h in self.hooks if h["event"] == event]

    def results(self) -> list[Record]:
        return self.data("tool.execution_complete")


def read_logs(folder: Path) -> dict[str, dict[str, list[Record]]]:
    """Every session's log below ``session-state``; a line still being
    written is left out."""
    logs: dict[str, dict[str, list[Record]]] = {}
    for path in folder.glob("*/events*.jsonl"):
        lines = path.read_bytes().split(b"\n")[:-1]
        logs.setdefault(path.parent.name, {})[path.name] = [
            json.loads(line) for line in lines
        ]
    # events.1.jsonl, events.2.jsonl, ..., and events.jsonl last.
    for name, files in logs.items():
        order = sorted(files, key=lambda f: (f == "events.jsonl", len(f), f))
        logs[name] = {f: files[f] for f in order}
    return dict(sorted(logs.items(), key=lambda kv: _began(kv[1])))


def _began(files: Mapping[str, list[Record]]) -> str:
    starts = [
        r["data"]["startTime"]
        for records in files.values()
        for r in records
        if r["type"] == "session.start"
    ]
    return str(starts[0]) if starts else ""


def load(folder: Path) -> Seen:
    """A recording, as the run it was made of. One of an export holds no
    log."""
    manifest = json.loads((folder / "manifest.json").read_text())

    def bodies(kind: str) -> list[Record]:
        return [
            {**entry, "body": (folder / entry["file"]).read_bytes()}
            for entry in manifest.get(kind, [])
        ]

    return Seen(
        read_logs(folder / "session-state"),
        bodies("hooks"),
        manifest["runs"],
        bodies("requests"),
        manifest.get("detached", {}),
    )


TOKENS = {
    "inputTokens": "input",
    "outputTokens": "output",
    "cacheReadTokens": "cache read",
    "cacheWriteTokens": "cache write",
    "reasoningTokens": "reasoning",
}


def _counts(usage: Record) -> Counter[str]:
    return Counter({name: usage.get(key) or 0 for key, name in TOKENS.items()})


def token_totals(seen: Seen) -> dict[str, Record]:
    """Per session, the tokens of the usage records in its log, and what
    Copilot itself says in its last ``session.shutdown``."""
    out: dict[str, Record] = {}
    for name in seen.logs:
        usages = [u["usage"] for u in seen.data("session.usage_record", name)]
        ends = seen.data("session.shutdown", name)
        total = sum(map(_counts, usages), Counter[str]())
        said = Counter[str]()
        calls = 0
        for metrics in (ends[-1]["modelMetrics"] if ends else {}).values():
            said += _counts(metrics["usage"])
            calls += metrics["requests"]["count"]
        out[name] = {
            "usage_records": {"calls": len(usages), **total},
            "shutdown": {"calls": calls, **said} if ends else None,
        }
    return out


def schema_problems(records: Sequence[Record], schema: Record) -> list[str]:
    """What a record lacks of the fields Copilot's own schema requires of
    its type. Not a full validation: Copilot writes null where its schema
    has a string."""
    definitions = schema["definitions"]

    def resolved(node: Record) -> Record:
        while "$ref" in node:
            node = definitions[node["$ref"].rsplit("/", 1)[1]]
        return node

    events = {}
    for option in resolved(schema)["anyOf"]:
        event = resolved(option)
        events[event["properties"]["type"].get("const")] = event
    out = set()
    for record in records:
        kind = record.get("type")
        if kind not in events:
            out.add(f"{kind} is no type of the schema")
            continue
        data = resolved(events[kind]["properties"]["data"])
        out |= {
            f"{kind} has no {key}"
            for key in events[kind]["required"]
            if key not in record
        }
        out |= {
            f"{kind}.data has no {key}"
            for key in data.get("required", [])
            if key not in record["data"]
        }
    return sorted(out)


# -- a session in a terminal ---------------------------------------------------

# The last thing Copilot draws of its start and of every answer.
READY = "tab next tab"
_CLEAR_INPUT = "\x15"
_ESCAPE = "\x1b"


@dataclass
class Live:
    """A Copilot CLI in a terminal, for what a scenario does in it. Mostly
    it waits for the hooks and the log, which are less often redrawn than
    the screen."""

    terminal: Terminal
    logs: Path
    hooks: Path
    gate: threading.Event
    # What the manifest is to say of the screen.
    notes: Record = field(default_factory=dict)

    def hooked(self, event: str) -> int:
        return sum(1 for h in read_hooks(self.hooks) if h["event"] == event)

    def logged(self, kind: str, contains: str = "") -> int:
        seen = Seen(read_logs(self.logs), [], [])
        return sum(contains in json.dumps(r) for r in seen.records(kind))

    def ready(self) -> None:
        self.terminal.shows(READY)

    def ask(self, prompt: str) -> None:
        """Send a prompt and wait until its turn is over."""
        before = self.hooked("agentStop")
        self.terminal.line(prompt)
        self.terminal.wait(
            f"end of {prompt!r}", lambda: self.hooked("agentStop") > before
        )

    def command(self, text: str, kind: str, contains: str = "") -> None:
        """Send a slash command and wait for the record it leaves."""
        before = self.logged(kind, contains)
        self.terminal.line(text)
        self.terminal.wait(
            f"{kind} after {text}", lambda: self.logged(kind, contains) > before
        )


def _two_prompts(live: Live) -> None:
    live.ask("first prompt")
    live.ask("second prompt")


def _clear(live: Live) -> None:
    live.ask("first prompt")
    # The new session has no log before its first prompt.
    live.terminal.line("/clear")
    live.terminal.wait("first session's end", lambda: live.hooked("sessionEnd") > 0)
    live.ask("second prompt")


def _fork(live: Live) -> None:
    _two_prompts(live)
    live.command("/fork", "session.info", "Forked")
    live.ask("third prompt")


def _rewind(live: Live) -> None:
    _two_prompts(live)
    live.terminal.line("/rewind")
    live.terminal.shows("Rewind to a previous point")
    live.terminal.key("\r")
    live.terminal.shows("Conversation only")
    live.terminal.key("\r")
    live.terminal.wait("the rewind", lambda: live.logged("session.info", "rewind") > 0)
    # The prompt taken back is in the input again.
    live.terminal.key(_CLEAR_INPUT)
    live.ask("third prompt")


def _compact(live: Live) -> None:
    _two_prompts(live)
    live.command("/compact", "session.compaction_complete")
    live.ask("third prompt")


def _interrupt(live: Live) -> None:
    live.terminal.line("first prompt")
    # The text itself, or the count of what has come: Copilot draws only the
    # cells that change, and either can come in two pieces.
    live.terminal.wait(
        "beginning of an answer",
        lambda: bool(re.search(r"start|\b6 B\b", live.terminal.since)),
    )
    live.terminal.key(_ESCAPE)
    live.terminal.shows("esc again to interrupt")
    live.terminal.key(_ESCAPE)
    live.terminal.wait("the interruption", lambda: live.logged("abort") > 0)
    live.gate.set()
    live.ask("second prompt")


def _answer_questions(live: Live) -> None:
    """The first question is answered with yes, the second with Escape."""
    asked = "Do you want to allow this tool call?"
    live.terminal.line("first prompt")
    live.terminal.shows(asked)
    drawn = live.terminal.since.split("Hook permission request")[-1].split(asked)[0]
    live.notes["question"] = [
        text for line in drawn.splitlines() if (text := line.strip(" │─╭╮╰╯\r"))
    ]
    live.terminal.key("\r")
    live.terminal.wait(
        "second question", lambda: live.logged("permission.requested") > 1
    )
    live.terminal.shows(asked)
    live.terminal.key(_ESCAPE)
    live.terminal.wait("second answer", lambda: live.logged("permission.completed") > 1)


# More prompts than the second rotation has ever needed here.
_ROTATION_PROMPTS = 30


def _rotate_twice(live: Live) -> None:
    """Copilot rotates its log when it finds the time, and the second time
    only once the new log has grown well past the copies it began with."""
    for n in range(1, _ROTATION_PROMPTS + 1):
        live.ask(f"prompt {n}")
        if n % 3 == 0:
            live.command("/compact", "session.compaction_complete")
        if len(list(live.logs.glob("*/events.*.jsonl"))) > 1:
            live.ask("last prompt")
            return
    raise SystemExit(f"the log was not rotated twice in {_ROTATION_PROMPTS} prompts")


# -- scenarios -----------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    """One Copilot process: ``-p prompt``, or a terminal with ``drive``."""

    prompt: str = ""
    args: tuple[str, ...] = ("--allow-all-tools",)
    # What the hooks answer in this run (tests/agents/record_hook.py).
    answers: tuple[Record, ...] = ()
    drive: Callable[[Live], None] | None = None
    fails: bool = False
    # Hook entries of this run beside the recorder's; {home} is replaced.
    more_hooks: tuple[tuple[str, Record], ...] = ()


@dataclass(frozen=True)
class Scenario:
    name: str
    about: str
    runs: tuple[Run, ...]
    versions: tuple[str, ...] = (NEWEST,)
    # A provider of PROVIDERS, or the stub's answers.
    provider: str = ""
    stub: tuple[Reply, ...] = ()
    agents: Mapping[str, Sequence[Reply]] = field(default_factory=dict)
    aside: Reply | None = None
    events: tuple[str, ...] = EVENTS
    env: Mapping[str, str] = field(default_factory=dict)
    offline: bool = True
    # The protocol to export OpenTelemetry with, and whether with content.
    otlp: str = ""
    content: bool = True
    mcp: Callable[[Sandbox], list[str]] | None = None
    # preToolUse waits until the log names its tool call.
    until_logged: bool = False
    # Register probe_hook.py; run Copilot with its command sandbox on.
    probe: bool = False
    sandboxed: bool = False
    # The provider is in providers.json instead of the environment.
    saved_provider: bool = False
    # Stop a run after this many tool calls, for a model that goes on.
    max_calls: int = 0
    # What the log and the hooks must show, and what the export must.
    expect: Callable[[Seen], str] = field(default=lambda seen: "")
    exports: Callable[[Seen], str] = field(default=lambda seen: "")


def _rule(event: str, answer: Record | None, contains: str = "", **more: Any) -> Record:
    return {"event": event, "contains": contains, "answer": answer, **more}


REFUSED = "Flightdeck: refused for the recording"
STOPPED = "Flightdeck: this session was stopped. Do not call more tools; end your turn."
DENY = {"permissionDecision": "deny", "permissionDecisionReason": REFUSED}
ASK = {"permissionDecision": "ask", "permissionDecisionReason": REFUSED}
DENY_STOPPED = {**DENY, "permissionDecisionReason": STOPPED}
BLOCK = {"decision": "block", "reason": STOPPED}
INTERRUPT = {"behavior": "deny", "interrupt": True, "message": STOPPED}
MISSING = "{home}/no such folder/flightdeck"

cat_note = chat_calls(("bash", {"command": "cat note.txt", "description": "Read"}))
slow_cat = chat_calls(
    ("bash", {"command": "sleep 1; cat note.txt", "description": "Read"})
)
touch = chat_calls(("bash", {"command": "touch ran.txt", "description": "Touch"}))
echo = chat_calls(("reference-echo", {"text": "hello"}))
second_line = chat_message("bravo ", "line")
GATE = threading.Event()


def _prompts(*texts: str, **options: Any) -> tuple[Run, ...]:
    """Runs of one session, each resumed by the next."""
    return tuple(
        Run(text, ("--allow-all-tools", *(["--continue"] if n else [])), **options)
        for n, text in enumerate(texts)
    )


def _task(prompt: str, kind: str, name: str, mode: str = "sync") -> Reply:
    arguments = {
        "description": f"Run {name}",
        "prompt": prompt,
        "agent_type": kind,
        "name": name,
        "mode": mode,
    }
    return chat_calls(("task", arguments))


def _server(tag: str) -> Record:
    # The tag is on no protocol message; it tells the settings apart.
    return {
        "type": "stdio",
        "command": sys.executable,
        "args": [str(MCP_SERVER), tag],
        "tools": ["*"],
    }


def _one_server(box: Sandbox) -> list[str]:
    config = {"mcpServers": {"reference": _server("user")}}
    (box.home / ".copilot/mcp-config.json").write_text(json.dumps(config, indent=1))
    return []


def _every_source(box: Sandbox) -> list[str]:
    """Servers of the user, the workspace (with a comment and trailing
    commas), a plugin and the command line. Two names are in two places, and
    the user's settings of both start nothing, so that a call that succeeds
    shows that the other place wins."""
    copilot = box.home / ".copilot"
    nothing = {"type": "stdio", "command": "/usr/bin/false", "args": [], "tools": ["*"]}
    user = {"dotted.name": _server("user"), "shared": nothing, "taken": nothing}
    (copilot / "mcp-config.json").write_text(json.dumps({"mcpServers": user}))
    servers = ",\n".join(
        f'  "{n}": {json.dumps(_server("workspace"))}' for n in ("work", "shared")
    )
    (box.work / ".mcp.json").write_text(
        f'{{\n // a comment\n "mcpServers": {{\n{servers},\n }},\n}}\n'
    )
    plugin = box.root / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    about = {"name": "recording", "version": "1.0.0"}
    (plugin / ".claude-plugin/plugin.json").write_text(json.dumps(about))
    (plugin / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"plugged": _server("plugin")}})
    )
    result = box.run(
        ["copilot", "plugin", "install", plugin],
        timeout=VERSION_TIMEOUT_SECS,
        env={"COPILOT_OFFLINE": "true"},
    )
    if result.returncode:
        raise SystemExit(f"the plugin was not installed: {result.stderr[-2000:]}")
    extra = {n: _server("command line") for n in ("extra", "taken")}
    return ["--additional-mcp-config", json.dumps({"mcpServers": extra})]


# How the tools of those servers are named, and what the log says of each.
SOURCES = {
    "dotted-name-echo": ("dotted.name", "user"),
    "shared-echo": ("shared", "workspace"),
    "work-echo": ("work", "workspace"),
    "plugged-echo": ("plugged", "plugin"),
    "extra-echo": ("extra", "user"),
    "taken-echo": ("taken", "user"),
}


def _all(*checks: Callable[[Seen], str]) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        return next((said for c in checks if (said := c(seen))), "")

    return check


def _at_least(kind: str, least: int) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        count = len(seen.records(kind))
        return "" if count >= least else f"{count} records of {kind}, not {least}"

    return check


def _tool(name: str) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        called = {
            t["toolCallId"]
            for t in seen.data("tool.execution_start")
            if t["toolName"] == name
        }
        done = {r["toolCallId"] for r in seen.results() if r["success"]}
        return "" if called & done else f"no successful call of {name}"

    return check


def _calls(least: int) -> Callable[[Seen], str]:
    return _at_least("session.usage_record", least)


def _refused(code: str, words: str) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        found = [r.get("error") or {} for r in seen.results()]
        if any(e.get("code") == code and words in e["message"] for e in found):
            return ""
        return f"no result with {code} and {words!r}: {found}"

    return check


def _requests(*counts: int) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        got = tuple(r.get("model_requests") for r in seen.runs)
        return "" if got == counts else f"model requests {got}, not {counts}"

    return check


def _late(seen: Seen) -> str:
    """The log is not there at the first hooks, and behind at the others."""
    lines = {
        h["event"]: sum(h["watched"]["lines"].values())
        for h in seen.hooks
        if h.get("watched")
    }
    if lines.get("userPromptSubmitted") != 0 or lines.get("preToolUse") != 0:
        return f"there was a log at the first hooks: {lines}"
    if not 0 < lines.get("agentStop", 0) < len(seen.records()):
        return f"the log was not behind at agentStop: {lines}"
    return ""


def _nested(seen: Seen) -> str:
    started = seen.records("subagent.started")
    parents = [r["data"].get("parentId") for r in started]
    if [r["data"]["agentName"] for r in started] != ["general-purpose", "explore"]:
        return "not a general-purpose sub-agent and an explore one"
    if parents != [None, started[0]["agentId"]]:
        return f"their parents are {parents}"
    return ""


def _background(seen: Seen) -> str:
    order = [h["event"] for h in seen.hooks]
    if order.count("sessionEnd") != 2 or "subagentStop" not in order:
        return f"the hooks were {order}"
    first = order.index("sessionEnd")
    return "" if first < order.index("subagentStop") else "it ended before the session"


def _sources(seen: Seen) -> str:
    found = {
        t["toolName"]: (t.get("mcpServerName"), t.get("mcpConfigSource"))
        for t in seen.data("tool.execution_start")
    }
    if found != SOURCES:
        return f"the servers are {found}"
    if failed := [r for r in seen.results() if not r["success"]]:
        return f"calls failed: {failed}"
    waited = [
        h["watched"].get("waited_secs")
        for h in seen.hooks
        if h["event"] == "preToolUse"
    ]
    return "" if None not in waited else "a hook did not find its call in the log"


def _hook_failed(seen: Seen) -> str:
    failed = [
        e["hookType"] for e in seen.data("hook.end") if not e.get("success", True)
    ]
    return "" if failed == ["preMcpToolCall"] else f"failed hooks: {failed}"


def _blocked(seen: Seen) -> str:
    said = _requests(0)(seen)
    return said or ("there is a prompt" if seen.records("user.message") else "")


def _no_permission_after(seen: Seen) -> str:
    """The model went on after every refusal until it gave up by itself."""
    denied = [r for r in seen.results() if (r.get("error") or {}).get("code")]
    return (
        "" if denied and not any(r["success"] for r in seen.results()) else "a tool ran"
    )


def _stopped_at_once(seen: Seen) -> str:
    if "agentStop" in {h["event"] for h in seen.hooks}:
        return "agentStop ran"
    return _all(_requests(1, 1), _refused("rejected", STOPPED))(seen)


def _missing_binary(seen: Seen) -> str:
    ok = [r["success"] for r in seen.results()]
    if ok != [True, False]:
        return f"the tools' success was {ok}, not with the guard and not without"
    return _refused("denied", "hook errored")(seen)


def _reaches(everything: bool) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        reach = seen.detached.get("reach") or {}
        rest = {k: v for k, v in reach.items() if k != "the session logs"}
        lived = (
            seen.detached.get("outlived_its_hook"),
            seen.detached.get("outlived_copilot"),
        )
        if not reach.get("the session logs") or set(rest.values()) != {everything}:
            return f"the hook reaches {reach}"
        return "" if lived == (everything, everything) else f"it outlived {lived}"

    return check


def _resumed(seen: Seen) -> str:
    sources = [h.get("source") for h in seen.hooked("sessionStart")]
    if len(seen.logs) != 1 or sources != ["new", "resume"]:
        return f"{len(seen.logs)} sessions, started by {sources}"
    return ""


def _sessions(count: int, sources: list[str]) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        found = [h.get("source") for h in seen.hooked("sessionStart")]
        if len(seen.logs) != count or found != sources:
            return f"{len(seen.logs)} sessions, started by {found}"
        return ""

    return check


def _forked(seen: Seen) -> str:
    old, new = (seen.data("session.usage_record", s) for s in seen.logs)
    copied = [u for u in new if u in old]
    if len(old) != 2 or len(new) != 3 or len(copied) != 2:
        return f"{len(old)} and {len(new)} usage records, {len(copied)} of them copies"
    return ""


def _rewound(seen: Seen) -> str:
    said = [m["content"] for m in seen.data("user.message")]
    if said != ["first prompt", "third prompt"]:
        return f"the prompts in the log are {said}"
    [totals] = token_totals(seen).values()
    if (totals["usage_records"]["calls"], totals["shutdown"]["calls"]) != (2, 3):
        return f"the calls are {totals}"
    return ""


def _compacted(seen: Seen) -> str:
    done = seen.data("session.compaction_complete")
    if not (done and done[0].get("compactionTokensUsed")):
        return "no compaction with tokens"
    return _all(_calls(3), _requests(4))(seen)


def _error(kind: str) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        found = [e["errorType"] for e in seen.data("session.error")]
        ends = [h["reason"] for h in seen.hooked("sessionEnd")]
        if found != [kind] or ends != ["error"]:
            return f"errors {found}, ends {ends}"
        return ""

    return check


def _retried(seen: Seen) -> str:
    if seen.records("session.error") or not seen.hooked("errorOccurred"):
        return "no error at the hooks alone"
    return _all(_calls(1), _requests(2))(seen)


def _interrupted(seen: Seen) -> str:
    return _all(_at_least("abort", 1), _calls(1), _requests(2))(seen)


def _rotated(seen: Seen) -> str:
    [files] = seen.logs.values()
    names = list(files)
    if names != ["events.1.jsonl", "events.2.jsonl", "events.jsonl"]:
        return f"the files are {names}"
    copies = [
        r
        for records in files.values()
        for r in records
        if r["type"] == "session.usage_record" and r.get("checkpoint")
    ]
    return "a usage record is among the copies" if copies else ""


def _asked(seen: Seen) -> str:
    answers = [r["result"]["kind"] for r in seen.data("permission.completed")]
    if len(answers) != 2 or answers[0] != "approved" or answers[1] == "approved":
        return f"the answers are {answers}"
    question = seen.runs[0].get("question") or []
    return "" if REFUSED in question else f"the question is {question}"


def spans(seen: Seen) -> list[Record]:
    """Every span of the JSON trace requests, with its attributes by key."""
    return [
        {**span, "attributes": {a["key"]: a["value"] for a in span["attributes"]}}
        for request in seen.requests
        if request["path"] == "/v1/traces" and "json" in request["content_type"]
        for resource in json.loads(request["body"])["resourceSpans"]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    ]


def _spans(**least: int) -> Callable[[Seen], str]:
    """At least so many spans of each ``gen_ai.operation.name``."""

    def check(seen: Seen) -> str:
        names = Counter(
            s["attributes"].get("gen_ai.operation.name", {}).get("stringValue")
            for s in spans(seen)
        )
        short = {k: names[k] for k, n in least.items() if names[k] < n}
        return f"too few spans: {short}" if short else ""

    return check


def _exported(seen: Seen) -> str:
    paths = {r["path"] for r in seen.requests}
    return "" if paths == {"/v1/traces", "/v1/metrics"} else f"requests to {paths}"


def _no_content(seen: Seen) -> str:
    sent = b"".join(r["body"] for r in seen.requests)
    words = (READ, "bravo line", "cat note.txt")
    if any(w.encode() in sent for w in words):
        return "prompts, answers or arguments were exported"
    return ""


def _rotating(n: int) -> Answer:
    """One shell call for every prompt, with a long result."""
    if n % 2 == 0:
        return chat_message(f"answer {n // 2}")(n)
    command = "yes 'line of a long result' | head -n 150"
    return chat_calls(("bash", {"command": command, "description": "Print"}))(n)


MAIN, OUTER, INNER = "main prompt", "outer task", "inner task"
NESTED = {
    INNER: (cat_note, second_line),
    OUTER: (_task(INNER, "explore", "inner"), chat_message("outer done")),
    MAIN: (_task(OUTER, "general-purpose", "outer"), chat_message("main done")),
}

SCENARIOS = [
    # A provider.
    Scenario(
        "shell-tool-openai",
        "two model calls with one shell command between them, over the Responses API",
        (Run(READ),),
        provider="openai",
        expect=_all(_tool("bash"), _calls(2)),
    ),
    Scenario(
        "shell-tool-anthropic",
        "the same over the Messages API: the second call reads the cache the first one wrote",
        (Run(READ),),
        provider="anthropic",
        expect=_all(_tool("bash"), _calls(2)),
    ),
    Scenario(
        "every-tool-refused",
        "every tool refused with the words of a stop: what the model does then",
        (Run(READ, answers=(_rule("preToolUse", DENY_STOPPED),)),),
        provider="openai",
        max_calls=8,
        expect=_no_permission_after,
    ),
    # The stub model.
    Scenario(
        "shell-tool",
        "two model calls with one shell command between them",
        (Run(READ),),
        BOTH,
        stub=(cat_note, second_line),
        expect=_all(_tool("bash"), _calls(2), _requests(2)),
    ),
    Scenario(
        "log-late",
        "a slow command, with the connector's hooks only: how much of the log is on the disk when each hook starts",
        (Run(READ),),
        BOTH,
        stub=(slow_cat, second_line),
        events=CONNECTED,
        expect=_late,
    ),
    Scenario(
        "saved-provider",
        "the model comes from providers.json instead of the environment",
        (Run(READ, ("--allow-all-tools", "--model", "mine/stub-model")),),
        stub=(cat_note, second_line),
        saved_provider=True,
        expect=_all(_tool("bash"), _calls(2)),
    ),
    Scenario(
        "file-tools",
        "the tools that make, change, read and find files",
        (Run("go"),),
        stub=(
            chat_calls(("create", {"path": "{work}/made.txt", "file_text": PLANTED})),
            chat_calls(
                (
                    "edit",
                    {
                        "path": "{work}/made.txt",
                        "old_str": PLANTED,
                        "new_str": f"{PLANTED}-2",
                    },
                )
            ),
            chat_calls(
                ("view", {"path": "{work}/note.txt"}),
                ("grep", {"pattern": "bravo", "paths": "{work}"}),
                ("glob", {"pattern": "*.txt"}),
            ),
            chat_message("done"),
        ),
        expect=_all(*(_tool(t) for t in ("create", "edit", "view", "grep", "glob"))),
    ),
    Scenario(
        "apply-patch",
        "the patch tool OpenAI's models get: its argument is one text, no object",
        (Run("go"),),
        stub=(
            chat_calls(
                (
                    "apply_patch",
                    {
                        "input": f"*** Begin Patch\n*** Add File: made.txt\n+{PLANTED}\n*** End Patch\n"
                    },
                )
            ),
            chat_message("done"),
        ),
        env={
            "COPILOT_PROVIDER_MODEL_ID": "gpt-5.4-mini",
            "COPILOT_PROVIDER_WIRE_MODEL": "stub-model",
        },
        expect=_tool("apply_patch"),
    ),
    Scenario(
        "subagents-nested",
        "a general-purpose sub-agent that starts an explore sub-agent, which runs a command",
        (Run(MAIN),),
        BOTH,
        agents=NESTED,
        expect=_all(_nested, _calls(6)),
    ),
    Scenario(
        "subagent-in-background",
        "a sub-agent that works on after the answer: `sessionEnd` runs before it is done, and again at the end",
        (Run(MAIN),),
        agents={
            OUTER: (slow_cat, second_line),
            MAIN: (
                _task(OUTER, "general-purpose", "outer", "background"),
                chat_message("main done"),
            ),
        },
        expect=_background,
    ),
    Scenario(
        "mcp-sources",
        "a call of a tool of six MCP servers, set up in four places; the workspace's and the command line's settings win over the user's of the same name; each `preToolUse` waits until the log names its call",
        (Run("go"),),
        BOTH,
        stub=(
            chat_calls(
                *((name, {"text": server}) for name, (server, _) in SOURCES.items())
            ),
            chat_message("done"),
        ),
        mcp=_every_source,
        until_logged=True,
        expect=_sources,
    ),
    Scenario(
        "mcp-refused",
        "an MCP call that a `preToolUse` hook denies: the model goes on without it",
        (Run("go", answers=(_rule("preToolUse", DENY),)),),
        BOTH,
        stub=(echo, chat_message("done")),
        mcp=_one_server,
        expect=_all(_refused("denied", REFUSED), _requests(2)),
    ),
    Scenario(
        "mcp-asked",
        "an MCP call that a `preToolUse` hook answers with `ask` where nobody can be asked: Copilot refuses it",
        (Run("go", answers=(_rule("preToolUse", ASK),)),),
        stub=(echo, chat_message("done")),
        mcp=_one_server,
        expect=_all(_refused("denied", REFUSED), _requests(2)),
    ),
    Scenario(
        "terminal-mcp-asked",
        "the same in a terminal, twice: the question has the hook's words (`runs.question`), the first call is approved, the second not",
        (Run(drive=_answer_questions, answers=(_rule("preToolUse", ASK),)),),
        stub=(echo, echo, chat_message("done")),
        mcp=_one_server,
        expect=_asked,
    ),
    Scenario(
        "mcp-hook-fails",
        "a `preMcpToolCall` hook, which no documentation lists for a user's hook file, that exits 3: it is told the server and the tool, and the call goes through",
        (Run("go", answers=(_rule("preMcpToolCall", None, exit=3),)),),
        stub=(echo, chat_message("done")),
        mcp=_one_server,
        expect=_all(_hook_failed, _tool("reference-echo")),
    ),
    Scenario(
        "prompt-blocked",
        "a `userPromptSubmitted` hook that answers `block`: no model call, no prompt in the log, exit status 1",
        (Run(READ, answers=(_rule("userPromptSubmitted", BLOCK),), fails=True),),
        BOTH,
        stub=(second_line,),
        expect=_blocked,
    ),
    Scenario(
        "stop-at-permission",
        "a `permissionRequest` hook that answers `interrupt`, for a shell command and for an MCP call: the turn ends at once, without `agentStop`",
        tuple(
            Run(text, answers=(_rule("permissionRequest", INTERRUPT),))
            for text in ("shell prompt", "mcp prompt")
        ),
        BOTH,
        agents={"shell prompt": (touch,), "mcp prompt": (echo,)},
        mcp=_one_server,
        expect=_stopped_at_once,
    ),
    Scenario(
        "stop-in-subagent",
        "the same from inside a sub-agent: only the sub-agent ends, and the main agent goes on",
        (Run(MAIN, answers=(_rule("permissionRequest", INTERRUPT),)),),
        agents={
            OUTER: (touch,),
            MAIN: (_task(OUTER, "general-purpose", "outer"), chat_message("main done")),
        },
        expect=_all(_at_least("subagent.failed", 1), _requests(3)),
    ),
    Scenario(
        "hook-missing-binary",
        "a `preToolUse` hook whose program is gone: behind `|| exit 0` the tool runs, and as a bare `exec` every tool is refused",
        (
            Run(
                READ,
                more_hooks=(
                    (
                        "preToolUse",
                        {
                            "bash": f"'{MISSING}' agent-hook copilot preToolUse 2>/dev/null || exit 0"
                        },
                    ),
                ),
            ),
            Run(
                READ,
                more_hooks=(
                    (
                        "preToolUse",
                        {"exec": MISSING, "args": ["agent-hook", "copilot"]},
                    ),
                ),
            ),
        ),
        BOTH,
        agents={READ: (cat_note, second_line, cat_note, second_line)},
        expect=_missing_binary,
    ),
    Scenario(
        "hook-detached",
        "a `sessionStart` hook that starts a process of its own: the process outlives the hook and Copilot",
        (Run(READ),),
        BOTH,
        stub=(slow_cat, second_line),
        probe=True,
        expect=_reaches(True),
    ),
    Scenario(
        "hook-detached-sandboxed",
        "the same with Copilot's command sandbox on: hooks run inside it, reach neither the home nor a server on this machine, and the process ends with the hook",
        (Run(READ),),
        BOTH,
        stub=(slow_cat, second_line),
        probe=True,
        sandboxed=True,
        expect=_reaches(False),
    ),
    Scenario(
        "resume",
        "a session that ends and is resumed by a second process",
        _prompts("first prompt", "second prompt"),
        BOTH,
        stub=(chat_message("answer one"), chat_message("answer two")),
        expect=_all(_resumed, _calls(2)),
    ),
    Scenario(
        "terminal-clear",
        "/clear between two prompts: a second session; the first one's `sessionEnd` runs then",
        (Run(drive=_clear),),
        stub=(chat_message("answer one"), chat_message("answer two")),
        expect=_sessions(2, ["new", "new"]),
    ),
    Scenario(
        "terminal-fork",
        "two prompts, /fork, a third: the new session's log begins with copies of the old one's records, usage included",
        (Run(drive=_fork),),
        stub=tuple(chat_message(f"answer {n}") for n in ("one", "two", "three")),
        expect=_all(_sessions(2, ["new", "resume"]), _forked),
    ),
    Scenario(
        "terminal-rewind",
        "two prompts, /rewind before the second, a third: the second is gone from the log with its usage, and stays in Copilot's totals",
        (Run(drive=_rewind),),
        stub=tuple(chat_message(f"answer {n}") for n in ("one", "two", "three")),
        expect=_rewound,
    ),
    Scenario(
        "terminal-compact",
        "two prompts, /compact, a third: the call that wrote the summary has no usage record and is not in Copilot's totals; its tokens are in `session.compaction_complete`",
        (Run(drive=_compact),),
        stub=(
            chat_message("answer one"),
            chat_message("answer two"),
            chat_message("## Summary\n- two prompts"),
            chat_message("answer three"),
        ),
        expect=_compacted,
    ),
    Scenario(
        "terminal-interrupted",
        "Escape, twice, in the middle of an answer, then another prompt: `abort`, and no usage for the interrupted call",
        (Run(drive=_interrupt),),
        stub=(chat_message("start ", "end", held=GATE), chat_message("answer two")),
        expect=_interrupted,
    ),
    Scenario(
        "auth-error",
        "a key the provider refuses with HTTP 401, three times",
        (Run(READ, fails=True),),
        BOTH,
        stub=(http_error(401, "stub error text"),),
        expect=_error("authentication"),
    ),
    Scenario(
        "unknown-model",
        "a model the provider answers with HTTP 404",
        (Run(READ, fails=True),),
        stub=(http_error(404, "stub error text"),),
        expect=_error("query"),
    ),
    Scenario(
        "retry",
        "HTTP 500 once, then an answer: only the `errorOccurred` hook tells of it",
        (Run(READ),),
        stub=(http_error(500, "stub error text"), second_line),
        expect=_retried,
    ),
    Scenario(
        "terminal-rotation",
        "a session whose log is rotated twice: each archive has its own records, and the new log begins with copies of what the conversation still needs, never of usage",
        (Run(drive=_rotate_twice),),
        stub=(_rotating,),
        aside=chat_message("## Summary\n- a few prompts"),
        env={"COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES": "1000"},
        events=CONNECTED,
        expect=_rotated,
    ),
    # OpenTelemetry.
    Scenario(
        "tool-json",
        "two model calls with one shell command between them, content on",
        (Run(READ),),
        provider="anthropic",
        otlp="http/json",
        expect=_all(_tool("bash"), _calls(2)),
        exports=_spans(chat=2, execute_tool=1, invoke_agent=1),
    ),
    Scenario(
        "tool-no-content-protobuf",
        "the same without content, over protobuf, and with Copilot not offline",
        (Run(READ),),
        provider="openai",
        otlp="http/protobuf",
        content=False,
        offline=False,
        expect=_all(_tool("bash"), _calls(2)),
        exports=_no_content,
    ),
    Scenario(
        "mcp-json",
        "a call of an MCP tool, and one a hook refuses, content on",
        (Run("go", answers=(_rule("preToolUse", DENY, '"refuse me"'),)),),
        BOTH,
        stub=(
            chat_calls(
                ("reference-echo", {"text": "hello"}),
                ("reference-echo", {"text": "refuse me"}),
            ),
            chat_message("done"),
        ),
        mcp=_one_server,
        otlp="http/json",
        expect=_refused("denied", REFUSED),
        exports=_spans(chat=2, execute_tool=2),
    ),
    Scenario(
        "mcp-no-content-json",
        "the same call without content: the server is a hash",
        (Run("go"),),
        stub=(echo, chat_message("done")),
        mcp=_one_server,
        otlp="http/json",
        content=False,
        expect=_tool("reference-echo"),
        exports=_spans(chat=2, execute_tool=1),
    ),
    Scenario(
        "subagents-nested-json",
        "a sub-agent that starts another, content on",
        (Run(MAIN),),
        agents=NESTED,
        otlp="http/json",
        expect=_nested,
        exports=_spans(chat=6, invoke_agent=3),
    ),
    Scenario(
        "terminal-two-prompts-json",
        "a terminal session with two prompts, /compact and a third",
        (Run(drive=_compact),),
        stub=(
            chat_message("answer one"),
            chat_message("answer two"),
            chat_message("## Summary\n- two prompts"),
            chat_message("answer three"),
        ),
        otlp="http/json",
        expect=_compacted,
        exports=_spans(chat=3, invoke_agent=3),
    ),
    Scenario(
        "auth-error-json",
        "a key the provider refuses with HTTP 401",
        (Run(READ, fails=True),),
        stub=(http_error(401, "stub error text"),),
        otlp="http/json",
        expect=_error("authentication"),
        exports=_spans(chat=1),
    ),
]


# -- recording -----------------------------------------------------------------


def refuse_a_place_with_agents_above(folder: Path) -> None:
    """Copilot would offer the model the agents it finds there, and a
    recording would name them."""
    for above in (folder, *folder.parents):
        if found := [n for n in _READ_ABOVE if (above / n).exists()]:
            raise SystemExit(
                f"{above} has {found}, which Copilot reads from below; "
                "set TMPDIR to a folder that has none above it"
            )


def hook_file(scenario: Scenario, run: Run, where: Path, box: Sandbox, url: str) -> str:
    """The hook file of one run: the recorder's hook for every event, then
    what the scenario adds."""
    script = where / "record_hook.py"
    hooks: dict[str, list[Record]] = {}
    for event in scenario.events:
        words = [str(script), str(where / "hooks"), "--event", event]
        words += ["--watch", str(box.home / ".copilot/session-state")]
        if scenario.until_logged and event == "preToolUse":
            words += ["--until", "toolCallId"]
        hooks[event] = [{"exec": "/usr/bin/python3", "args": words}]
    if scenario.probe:
        words = [str(where / "probe_hook.py"), str(where), str(box.home), url]
        hooks["sessionStart"].append({"exec": "/usr/bin/python3", "args": words})
    for event, entry in run.more_hooks:
        text = json.dumps(entry).replace("{home}", str(box.home))
        hooks.setdefault(event, []).append(json.loads(text))
    common = {"type": "command", "timeoutSec": HOOK_TIMEOUT_SECS}
    full = {
        e: [{**common, **entry} for entry in entries] for e, entries in hooks.items()
    }
    return json.dumps({"version": 1, "hooks": full}, indent=1)


def reduced(record: Record, scripted: bool) -> Record:
    """A log record without what no test needs or nobody may see: opaque
    values by their key, however short, Copilot's own texts and the hashes
    of them and, when no script wrote them (``scripted``), the words of the
    model but the one answer the prompts ask for."""
    out: Record = _without_opaque(record)
    data = out["data"]
    if out["type"] in _INJECTED:
        data["content"] = DROPPED
    if "promptCacheBreakState" in data:
        data["promptCacheBreakState"] = []
    if out["type"] == "assistant.message" and not scripted:
        if data["content"] not in ("", ANSWER):
            data["content"] = DROPPED
        if data.get("reasoningText"):
            data["reasoningText"] = DROPPED
        for block in (data.get("reasoningBlocks") or {}).get("blocks", []):
            block |= {
                k: DROPPED for k in ("thinking", "summary", "content") if block.get(k)
            }
    return out


def _without_opaque(node: Any) -> Any:
    if isinstance(node, list):
        return [_without_opaque(v) for v in node]
    if not isinstance(node, dict):
        return node
    return {
        k: OPAQUE if k in _OPAQUE and isinstance(v, str) else _without_opaque(v)
        for k, v in node.items()
    }


def _blank(node: Any) -> Any:
    """A tree with its keys and without its texts."""
    if isinstance(node, dict):
        return {k: _blank(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_blank(v) for v in node]
    return DROPPED if isinstance(node, str) else node


# What a message and a part of it are, beside what they say.
_MESSAGE_NAMES = {"role", "finish_reason"}
_PART_NAMES = {"type", "id", "name", "mcp_server_name", "mcp_tool_name"}


def _said(message: Record) -> Record:
    """A message of a span without what a model said in it: only the keys
    known to hold none of it keep their texts."""
    if message.get("role") != "assistant":
        return message
    out: Record = {
        k: v if k in _MESSAGE_NAMES else _blank(v) for k, v in message.items()
    }
    out["parts"] = [
        {
            k: v
            if k in _PART_NAMES or (k == "content" and v in ("", ANSWER))
            else _blank(v)
            for k, v in part.items()
        }
        for part in message.get("parts", [])
    ]
    return out


def reduced_text(key: str, text: str, scripted: bool) -> str:
    """The text of a span's attribute, by the rules of ``reduced``."""
    if key == _SYSTEM_INSTRUCTIONS:
        return NO_INSTRUCTIONS
    if key == _TOOL_DESCRIPTION:
        return DROPPED
    if scripted or key not in _MESSAGES | _ARGUMENTS:
        return text
    try:
        node = json.loads(text)
    except ValueError:
        return DROPPED
    node = [_said(m) for m in node] if key in _MESSAGES else _blank(node)
    return json.dumps(node, ensure_ascii=False, separators=(",", ":"))


def reduced_request(request: Record, scripted: bool) -> Record:
    """An export without Copilot's own texts and a real model's words. Only
    traces hold any."""
    if request["path"] != "/v1/traces":
        return request
    if "json" in request["content_type"]:
        doc = json.loads(request["body"])
        for resource in doc["resourceSpans"]:
            for scope in resource["scopeSpans"]:
                for span in scope["spans"]:
                    for a in span.get("attributes", []):
                        if "stringValue" in a["value"]:
                            a["value"]["stringValue"] = reduced_text(
                                a["key"], a["value"]["stringValue"], scripted
                            )
        return {**request, "body": json.dumps(doc).encode()}
    message: Any = SIGNALS[request["path"]][1]
    export = message.FromString(request["body"])
    for resource in export.resource_spans:
        for scope in resource.scope_spans:
            for span in scope.spans:
                for a in span.attributes:
                    if a.value.HasField("string_value"):
                        a.value.string_value = reduced_text(
                            a.key, a.value.string_value, scripted
                        )
    return {**request, "body": export.SerializeToString()}


def reduced_hook(hook: Record, scripted: bool) -> Record:
    """What a hook read, without a real model's words."""
    if scripted:
        return hook
    payload = {
        k: _blank(v) if k in _HOOK_ARGUMENTS else v
        for k, v in json.loads(hook["body"]).items()
    }
    # A sub-agent's answer.
    if payload.get("response") not in (None, "", ANSWER):
        payload["response"] = DROPPED
    return {**hook, "body": json.dumps(payload).encode()}


def cleaner(scrub: Callable[[str], str]) -> Callable[[str], str]:
    """``scrub``, then what only Copilot's recordings hold."""
    numbers: dict[str, str] = {}

    def number(match: re.Match[str]) -> str:
        prefix = match.group(1)
        seen = sum(1 for k in numbers if k.startswith(f"{prefix}_"))
        return numbers.setdefault(match.group(0), f"{prefix}_{seen + 1:032d}")

    ids = without_provider_ids(scrub)

    def clean(text: str) -> str:
        text = ids(_ANTHROPIC_ID.sub(number, text))
        text = _OPAQUE_IN_TEXT.sub(rf"\g<1>{OPAQUE}", text)
        return without_blobs(text, keep=_HASHES)

    return clean


def _filled(reply: Reply, box: Sandbox) -> Reply:
    """A scripted answer with {work} replaced: the tools want whole paths."""

    def filled(n: int) -> Answer:
        answer = reply(n)
        body = answer.body.replace(b"{work}", str(box.work).encode())
        return Answer(
            answer.status, answer.content_type, body, answer.rest, answer.until
        )

    return filled


def _prepare(
    box: Sandbox, scenario: Scenario, stub: StubModel | None, bwrap: Path | None
) -> dict[str, str]:
    """Write what the scenario needs; the environment of its runs."""
    (box.work / "note.txt").write_text(NOTE)
    copilot = box.home / ".copilot"
    trusted = {"trustedFolders": [str(box.work)]}
    (copilot / "config.json").write_text(json.dumps(trusted))
    env = {"COPILOT_OFFLINE": json.dumps(scenario.offline)}
    if stub and scenario.saved_provider:
        provider = {
            "name": "mine",
            "type": "openai",
            "wireApi": "completions",
            "baseUrl": stub.base_url,
            "apiKey": STUB_KEY,
        }
        saved = {
            "providers": [provider],
            "models": [{"id": "stub-model", "provider": "mine"}],
        }
        (copilot / "providers.json").write_text(json.dumps(saved, indent=1))
    elif stub:
        env["COPILOT_PROVIDER_BASE_URL"] = stub.base_url
        env["COPILOT_PROVIDER_API_KEY"] = STUB_KEY
        env["COPILOT_MODEL"] = "stub-model"
    else:
        env |= PROVIDERS[scenario.provider]
        env["COPILOT_PROVIDER_API_KEY"] = os.environ[KEYS[scenario.provider]]
    if scenario.probe:
        (box.home / "data").mkdir()
        (box.home / "data/file").write_text("")
        (box.home / "program").write_text("#!/bin/sh\nexit 0\n")
        (box.home / "program").chmod(0o755)
    if scenario.sandboxed:
        settings = {"sandbox": {"enabled": True}}
        (copilot / "settings.json").write_text(json.dumps(settings))
        if bwrap:
            for name in ("bwrap", "slirp4netns"):
                (box.bin / name).symlink_to((bwrap / "usr/bin" / name).resolve())
            libraries = [str(p) for p in (bwrap / "usr/lib").glob("*-linux-gnu")]
            env["LD_LIBRARY_PATH"] = os.pathsep.join(libraries)
    return {**env, **scenario.env}


def _otlp_env(scenario: Scenario, endpoint: str) -> dict[str, str]:
    """As a run without Flightdeck's binary sets it, in CI for example. The
    attributes go in the resource and in the header too: Copilot leaves
    ``host.name`` out of its resource, and that shows here."""
    attributes = {
        "host.name": "host",
        "flightdeck.capture_prompts": json.dumps(scenario.content),
    }
    listed = ",".join(f"{k}={v}" for k, v in attributes.items())
    env = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
        "OTEL_EXPORTER_OTLP_PROTOCOL": scenario.otlp,
        "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {TOKEN},"
        f"{ATTRIBUTES_HEADER}={urllib.parse.quote(listed)}",
        "OTEL_RESOURCE_ATTRIBUTES": listed,
    }
    if scenario.content:
        env["OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT"] = "SPAN_ONLY"
    return env


def _run(
    box: Sandbox,
    scenario: Scenario,
    run: Run,
    more: list[str],
    env: dict[str, str],
    hooks: Path,
) -> tuple[list[str], Record]:
    """Run one process; the command and its outcome."""
    command = ["copilot", *run.args, *more]
    logs = box.home / ".copilot/session-state"
    if run.drive:
        GATE.clear()
        terminal = Terminal(box, command, env)
        live = Live(terminal, logs, hooks, GATE)
        try:
            live.ready()
            run.drive(live)
            terminal.line("/exit")
            status, _ = terminal.end()
        finally:
            GATE.set()
        return command, {"exit_code": status, **live.notes}

    def enough() -> bool:
        calls = sum(1 for h in read_hooks(hooks) if h["event"] == "preToolUse")
        return bool(scenario.max_calls) and calls > scenario.max_calls

    command += ["-p", run.prompt]
    result = box.run(command, timeout=RUN_TIMEOUT_SECS, env=env, until=enough)
    if not result.stopped and (result.returncode != 0) != run.fails:
        said = f"{result.stderr}\n{result.stdout}"[-2000:]
        raise SystemExit(f"copilot ended with {result.returncode}: {said}")
    outcome: Record = {"exit_code": result.returncode}
    if result.stopped:
        outcome["stopped_by_the_recorder"] = True
    return command, outcome


def _detached(where: Path, hooks: Sequence[Record], ended: int) -> Record:
    """What the probe's process did after the hook and after Copilot."""
    beats = where / BEATS

    def last() -> int:
        lines = beats.read_text().split("\n")[:-1] if beats.exists() else []
        return int(lines[-1]) if lines else 0

    deadline = time.monotonic() + BEAT_LIMIT_SECS
    while last() <= ended and time.monotonic() < deadline:
        time.sleep(POLL_SECS)
    # The hook itself was over when the next event's ran.
    after = next(
        int(h["started_unix_nano"]) for h in hooks if h["event"] == "preToolUse"
    )
    reach = where / REACH
    return {
        "reach": json.loads(reach.read_text()) if reach.exists() else {},
        "outlived_its_hook": last() > after,
        "outlived_copilot": last() > ended,
    }


def _schema(box: Sandbox, version: str) -> Record:
    """The schema of the log that Copilot unpacks beside its own code."""
    pattern = f".cache/copilot/pkg/*/{version}/schemas/session-events.schema.json"
    paths = [*box.home.glob(pattern)]
    if len(paths) != 1:
        raise SystemExit(f"Copilot {version} brought {len(paths)} schemas of its log")
    schema: Record = json.loads(paths[0].read_text())
    return schema


def record(
    scenario: Scenario,
    copilot: Path,
    version: str,
    out_dir: Path,
    bwrap: Path | None = None,
) -> Counter[str]:
    """Record one scenario and return how often each record was written."""
    refuse_a_place_with_agents_above(BASE.resolve())
    receiver = Recorder()
    receiver.start()
    with contextlib.ExitStack() as stack:
        stack.callback(receiver.shutdown)
        box = stack.enter_context(Sandbox({"copilot": copilot}, base=BASE))
        stub = None
        if not scenario.provider:
            stub = StubModel(
                *(_filled(r, box) for r in scenario.stub),
                aside=scenario.aside,
                agents=scenario.agents,
            )
            stack.enter_context(stub)
        env = _prepare(box, scenario, stub, bwrap)
        # Copilot's own sandbox shows a hook the project and little else.
        where = box.work if scenario.sandboxed else box.root
        hooks = where / "hooks"
        hooks.mkdir()
        for name in ("record_hook.py", "probe_hook.py"):
            shutil.copy(HERE / name, where)
        more = scenario.mcp(box) if scenario.mcp else []
        if scenario.otlp:
            env |= _otlp_env(scenario, receiver.endpoint)
        installed = box.home / ".copilot/hooks/flightdeck.json"
        installed.parent.mkdir(exist_ok=True)
        url = f"{stub.base_url}/models" if stub else ""
        runs: list[Record] = []
        commands: list[list[str]] = []
        config: list[str] = []
        for run in scenario.runs:
            text = hook_file(scenario, run, where, box, url)
            installed.write_text(text)
            (hooks / ANSWERS).write_text(json.dumps(run.answers))
            before = len(stub.model_requests) + len(stub.aside_requests) if stub else 0
            command, outcome = _run(box, scenario, run, more, env, hooks)
            if stub:
                made = len(stub.model_requests) + len(stub.aside_requests)
                outcome["model_requests"] = made - before
            if run.answers:
                outcome["hooks_answer"] = list(run.answers)
            runs.append(outcome)
            commands.append(command)
            if text not in config:
                config.append(text)
        ended = time.time_ns()
        if scenario.otlp:
            receiver.wait_quiet(QUIET_SECS, QUIET_DEADLINE_SECS)
        read = read_hooks(hooks)
        seen = Seen(
            read_logs(box.home / ".copilot/session-state"),
            read,
            runs,
            receiver.requests,
            _detached(where, read, ended) if scenario.probe else {},
        )
        missing = scenario.expect(seen)
        if scenario.otlp:
            missing = missing or _exported(seen) or scenario.exports(seen)
        if missing:
            raise SystemExit(
                f"scenario {scenario.name} not written: {missing}. If the model "
                "did not do what was asked, run it again"
            )
        everything = [r for f in seen.logs.values() for rs in f.values() for r in rs]
        if problems := schema_problems(everything, _schema(box, version)):
            raise SystemExit(
                f"scenario {scenario.name} not written; Copilot's schema: {problems}"
            )
        extra = {
            str(box.home): "/home/user",
            str(box.bin): "/usr/local/bin",
            str(box.root): "/tmp/sandbox",
            # A tool shows a file it changed as a/<path without the slash>.
            str(copilot.resolve().parent): "/usr/local/lib/copilot",
            receiver.endpoint: RECORDED_ENDPOINT,
        }
        if stub:
            extra[stub.root_url] = RECORDED_STUB
        clean = cleaner(scrubber(box.work, extra=extra))
        manifest: Record = {
            "scenario": scenario.name,
            "about": scenario.about,
            "agent": "copilot",
            "version": version,
            "system": f"{platform.system()} {platform.machine()}",
            "source": "recorded",
            "provider": scenario.provider or "stub model",
            "offline": scenario.offline,
            "content": scenario.content,
            "commands": commands,
            "config": config,
            "runs": runs,
            "tokens": token_totals(seen),
        }
        if scenario.env:
            manifest["env"] = dict(scenario.env)
        if seen.detached:
            manifest["detached"] = seen.detached
        scripted = stub is not None
        write_scenario(
            [reduced_request(r, scripted) for r in seen.requests],
            out_dir,
            _cleaned(manifest, clean),
            clean,
            hooks=[reduced_hook(h, scripted) for h in read],
            files={
                f"session-state/{session}/{name}": [
                    reduced(r, scripted) for r in records
                ]
                for session, files in ({} if scenario.otlp else seen.logs).items()
                for name, records in files.items()
            },
        )
        return Counter(r["type"] for r in everything)


def _cleaned(node: Any, clean: Callable[[str], str]) -> Any:
    if isinstance(node, dict):
        return {k: _cleaned(v, clean) for k, v in node.items()}
    if isinstance(node, list):
        return [_cleaned(v, clean) for v in node]
    return clean(node) if isinstance(node, str) else node


def _version(copilot: Path) -> str:
    with Sandbox({"copilot": copilot}, base=BASE) as box:
        env = {"COPILOT_OFFLINE": "true"}
        out = box.run(
            ["copilot", "--version"], timeout=VERSION_TIMEOUT_SECS, env=env
        ).stdout
    match = re.search(r"GitHub Copilot CLI (\d+\.\d+\.\d+[-\w]*)", out)
    if not match:
        raise SystemExit(f"cannot read the Copilot CLI version from {out!r}")
    return match.group(1)


def outside_a_checkout(name: str) -> Path:
    """The folder for session logs: a commit cannot pick one up there."""
    folder = Path(name).expanduser().resolve()
    for above in (folder, *folder.parents):
        if (above / ".git").exists():
            raise argparse.ArgumentTypeError(
                f"{folder} is inside the git checkout {above}; "
                "a session log is not to be committed"
            )
    return folder


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--copilot", type=Path, required=True)
    parser.add_argument("--stub-only", action="store_true")
    parser.add_argument("--bwrap", type=Path)
    parser.add_argument("--session-logs", type=outside_a_checkout, metavar="FOLDER")
    parser.add_argument("scenarios", nargs="*")
    args = parser.parse_args(argv)
    version = _version(args.copilot)
    # Another version is recorded with the newest one's scenarios.
    of = version if version in BOTH else NEWEST
    known = {s.name: s for s in SCENARIOS if of in s.versions}
    unknown = sorted(set(args.scenarios) - known.keys())
    if unknown:
        parser.error(f"no scenarios {unknown} for {version}; known: {sorted(known)}")
    chosen = [known[n] for n in args.scenarios] or [
        s for s in known.values() if s.otlp or args.session_logs
    ]
    if not args.session_logs and (logs := [s.name for s in chosen if not s.otlp]):
        parser.error(f"{logs} record the session log; name a --session-logs folder")
    if args.stub_only:
        chosen = [s for s in chosen if not s.provider]
    needed = {KEYS[s.provider] for s in chosen if s.provider}
    if unset := sorted(k for k in needed if not os.environ.get(k)):
        parser.error(f"{unset} not set; --stub-only needs none")
    if (
        any(s.sandboxed for s in chosen)
        and not args.bwrap
        and not Path("/usr/bin/bwrap").exists()
    ):
        parser.error("hook-detached-sandboxed needs bubblewrap; see --bwrap")
    for scenario in chosen:
        place = FIXTURES / "otlp" if scenario.otlp else args.session_logs
        root = place / f"copilot-{version}"
        with tempfile.TemporaryDirectory() as tmp:
            # Beside the old recording, which stays when this one fails.
            new = Path(tmp) / root.name / scenario.name
            counts = record(scenario, args.copilot, version, new, args.bwrap)
            shutil.rmtree(root / scenario.name, ignore_errors=True)
            shutil.copytree(new, root / scenario.name)
        print(f"recorded {scenario.name}: {sum(counts.values())} records", flush=True)


if __name__ == "__main__":
    main()
