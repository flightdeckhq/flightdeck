"""Record Gemini CLI's OTLP export, and what its hooks read, as fixtures.

    python tests/otlp/record_gemini_cli.py --gemini <program> [scenario ...]

``--gemini`` is the program of the version to record, installed into a
folder of its own:

    npm install --prefix ~/.cache/fd-gemini-cli --ignore-scripts @google/gemini-cli@<version>
    # then --gemini ~/.cache/fd-gemini-cli/node_modules/.bin/gemini

Each scenario runs the real Gemini CLI in the agent sandbox
(tests/agents/sandbox.py) with a throwaway home whose settings.json has
the telemetry and the hooks ``flightdeck connect`` writes, its telemetry
pointed at a local recorder, and writes the requests, scrubbed, to
``tests/fixtures/otlp/gemini-cli-<version>/<scenario>/``. The folder it
works in is trusted by that home's trustedFolders.json, as a user's is, and
not with ``--skip-trust``. Naming scenarios records only those; naming none
records all. An old recording stays until the new one is written.

The scenarios marked "Google" in ``SCENARIOS`` make a few short model calls
with ``GEMINI_API_KEY``, which only the one Gemini CLI process gets. The
others run against tests/agents/stub_model.py and need no key
(``--stub-only`` records just those). Two of them drive the CLI in a
pseudo-terminal, as a person does. Run it by hand, never in CI.

A scenario states what its recording must show and is not written when the
run did not show it. A model does not always do as asked: run it again.

What is replaced beside what recorder.py replaces: base64 runs (a thought's
signature), Google's ids of its answers, the size of the heap, which tells
the machine's memory, and all but the beginning of Gemini CLI's own system
prompt and of its list of tools.

Needs ``opentelemetry-proto``, and ``mcp`` for the MCP scenarios: the
environment of the sensor's dev dependencies has both. Linux and macOS.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import platform
import pty
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# This file is run as a script; its neighbours and tests/agents are not on
# the path then.
sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parents[1]),
]
from agents.record_hook import ANSWERS, read_hooks  # noqa: E402
from agents.sandbox import AGENTS, Sandbox  # noqa: E402
from agents.stub_model import (  # noqa: E402
    Answer,
    Reply,
    StubModel,
    gemini_calls,
    gemini_error,
    gemini_message,
)
from fixture_checks import FIXTURES, HEAP_FLAG  # noqa: E402
from recorder import (  # noqa: E402
    ATTRIBUTES_HEADER,
    REPO,
    Recorder,
    log_records,
    scrubber,
    without_blobs,
    write_scenario,
)

# The cheapest current model that shows every behaviour recorded here.
MODEL = "gemini-3.5-flash-lite"
# A run is a few short model turns; this bounds a stuck one.
RUN_TIMEOUT_SECS = 180.0
# `gemini --version` takes about two seconds; this allows for a loaded machine.
VERSION_TIMEOUT_SECS = 60.0
# Gemini CLI exports its logs every second and everything once more at its end.
QUIET_SECS = 2.5
QUIET_DEADLINE_SECS = 15.0
# In milliseconds, as Gemini CLI has it. A hook here takes well under one.
HOOK_TIMEOUT_MS = 10_000
# What the recorded addresses are replaced by: OTLP/HTTP's own port, the one
# after it for a second collector, and a port for the stub model.
RECORDED_ENDPOINT = "http://127.0.0.1:4318"
RECORDED_OTHER_ENDPOINT = "http://127.0.0.1:4319"
RECORDED_STUB = "http://127.0.0.1:8080"

# The hooks connect registers, all of them (``--enforce``).
HOOK_EVENTS = ("SessionStart", "SessionEnd", "BeforeAgent", "BeforeModel", "BeforeTool")
# The name connect gives them; Gemini CLI reports each run under it.
HOOK_NAME = "flightdeck"
TOKEN = "tok_dev"

# How much of Gemini CLI's system prompt and list of tools a recording
# keeps: they are the same with every call and make up most of a request.
_BOILERPLATE_KEPT = 200
_BOILERPLATE = re.compile(
    r'(?:\[\{"type":"text","content":)?"You are |\[\{"functionDeclarations":'
)
_HEAP = re.compile(r"--max-old-space-size=\d+")
_RESPONSE_ID = re.compile(rb'responseId[\\]*"\s*:\s*[\\]*"([\w-]+)')

NOTE = "alpha line\nbravo line\ncharlie line\n"
AGENT_FILE = f"""---
name: line-reader
description: Reads a file and returns its second line.
tools:
  - read_file
model: {MODEL}
max_turns: 5
---
Read the file you are given with read_file, then call complete_task with its
second line and nothing else.
"""

Record = dict[str, Any]


# -- a terminal ----------------------------------------------------------------

# Wide enough that nothing waited for is broken over two lines.
_ROWS, _COLUMNS = 50, 160
# Escape sequences: CSI, OSC and the two-character ones.
_ESCAPES = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_=>78])"
)
# How long any one thing on the screen may take, on a loaded machine.
_SCREEN_LIMIT_SECS = 60.0
_LOOK_SECS = 0.05
# Gemini CLI takes an Enter that follows a key at once for part of a paste.
_BEFORE_ENTER_SECS = 0.5
# A screen that nothing was drawn on for this long is done: Gemini CLI loses
# keys typed while it starts a session, and draws several times a second then.
_SETTLED_SECS = 1.0


class Terminal:
    """A program of the sandbox in a pseudo-terminal. ``since`` is what it
    drew after the last key; a screen drawn again repeats its text."""

    def __init__(self, box: Sandbox, argv: Sequence[str], env: dict[str, str]) -> None:
        self._master, slave = pty.openpty()
        size = struct.pack("HHHH", _ROWS, _COLUMNS, 0, 0)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, size)
        try:
            self.process = box.start(
                argv,
                env={**env, "TERM": "xterm-256color"},
                stdin=slave,
                stdout=slave,
                stderr=slave,
            )
        finally:
            os.close(slave)
        self._drawn = b""
        self._drawn_at = time.monotonic()
        self._mark = 0
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        # Linux ends a terminal nobody holds any more with EIO.
        with contextlib.suppress(OSError):
            while chunk := os.read(self._master, 65536):
                self._drawn += chunk
                self._drawn_at = time.monotonic()

    @property
    def since(self) -> str:
        return _ESCAPES.sub("", self._drawn[self._mark :].decode(errors="replace"))

    def wait(self, what: str, seen: Callable[[], bool]) -> float:
        """Wait until ``seen``; how long it took."""
        started = time.monotonic()
        while not seen():
            if time.monotonic() - started > _SCREEN_LIMIT_SECS:
                raise SystemExit(f"no {what} on the terminal: {self.since[-3000:]}")
            if self.process.poll() is not None and not seen():
                raise SystemExit(f"gemini ended before {what}: {self.since[-3000:]}")
            time.sleep(_LOOK_SECS)
        return time.monotonic() - started

    def shows(self, text: str) -> float:
        return self.wait(repr(text), lambda: text in self.since)

    def key(self, keys: str) -> None:
        self._mark = len(self._drawn)
        os.write(self._master, keys.encode())

    def line(self, text: str) -> None:
        """Type a line and send it, once the screen is at rest."""
        self.wait("rest", lambda: time.monotonic() - self._drawn_at >= _SETTLED_SECS)
        self.key(text)
        self.shows(text)
        time.sleep(_BEFORE_ENTER_SECS)
        self.key("\r")

    def end(self) -> tuple[int, float]:
        """Wait for the program's end: its exit status, how long it took."""
        started = time.monotonic()
        try:
            status = self.process.wait(_SCREEN_LIMIT_SECS)
        except subprocess.TimeoutExpired:
            raise SystemExit(f"gemini goes on: {self.since[-3000:]}") from None
        took = time.monotonic() - started
        self._reader.join(_SCREEN_LIMIT_SECS)
        os.close(self._master)
        return status, took


READY = "Type your message"


def _ask(terminal: Terminal, prompt: str, answer: str) -> None:
    terminal.line(prompt)
    terminal.shows(answer)
    terminal.shows(READY)


def clear_and_resume(terminal: Terminal, hooks: Path) -> None:
    """Two prompts, /clear, a prompt, /resume back to the first session, a
    prompt, /quit."""

    def starts() -> int:
        return sum(1 for h in read_hooks(hooks) if h["event"] == "SessionStart")

    terminal.shows(READY)
    terminal.wait("first session", lambda: starts() == 1)
    _ask(terminal, "first prompt", "answer one")
    _ask(terminal, "second prompt", "answer two")
    terminal.line("/clear")
    terminal.wait("second session", lambda: starts() == 2)
    terminal.shows(READY)
    _ask(terminal, "third prompt", "answer three")
    terminal.line("/resume")
    terminal.shows("Chat Sessions (2 total)")
    terminal.key("\x1b[B")
    terminal.shows("❯ #2")
    terminal.key("\r")
    terminal.shows("answer two")
    terminal.shows(READY)
    _ask(terminal, "fourth prompt", "answer four")
    terminal.line("/quit")


def reject_a_tool(terminal: Terminal, hooks: Path) -> None:
    """A shell command the user refuses with Escape, then a prompt."""
    terminal.shows(READY)
    terminal.line("first prompt")
    terminal.shows("No, suggest changes (esc)")
    terminal.key("\x1b")
    terminal.shows(READY)
    _ask(terminal, "second prompt", "answer two")
    terminal.line("/quit")


# -- scenarios -----------------------------------------------------------------


@dataclass
class Seen:
    """What a scenario produced, before scrubbing."""

    records: list[Record]
    hooks: list[Record]
    runs: list[Record]
    # The session.id of each request's resource, in order, each once.
    resource_sessions: list[str]
    # How many requests the saved address and the other one got.
    ours: int
    others: int

    def named(self, name: str) -> list[Record]:
        return [r for r in self.records if r.get("event.name") == f"gemini_cli.{name}"]

    def hooked(self, event: str) -> list[Record]:
        return [json.loads(h["body"]) for h in self.hooks if h["event"] == event]

    def sessions(self, name: str = "user_prompt") -> list[str]:
        """The sessions of these records, in order, each run of one once."""
        out: list[str] = []
        for r in self.named(name):
            if out[-1:] != [r["session.id"]]:
                out.append(r["session.id"])
        return out


@dataclass(frozen=True)
class Run:
    """One Gemini CLI process: headless with ``prompt``, or in a terminal
    with ``drive``."""

    prompt: str = ""
    args: tuple[str, ...] = ()
    # What the hooks answer in this run (tests/agents/record_hook.py).
    answers: tuple[Record, ...] = ()
    drive: Callable[[Terminal, Path], None] | None = None
    fails: bool = False


@dataclass(frozen=True)
class Scenario:
    name: str
    about: str
    runs: tuple[Run, ...]
    content: bool = True
    # The stub's answers; none means Google.
    stub: tuple[Reply, ...] = ()
    mcp: bool = False
    agent: bool = False
    # A .env in the project that names another collector.
    dotenv: bool = False
    expect: Callable[[Seen], str] = field(default=lambda seen: "")


def _rule(event: str, answer: Record, contains: str = "") -> Record:
    return {"event": event, "contains": contains, "answer": answer}


STOP = {
    "continue": False,
    "stopReason": "Flightdeck: stopped for the recording",
}
DENY = {
    "decision": "deny",
    "reason": "Flightdeck: refused for the recording",
}
READ = "Read the file note.txt and reply with its second line only"
ECHO = "Call the echo tool of the reference MCP server with the text hello, then reply with its result only"
DELEGATE = (
    "Use the line-reader agent on the file note.txt, then reply with its answer only"
)
READ_CALL = gemini_calls(("read_file", {"file_path": "note.txt"}))
ECHO_CALL = gemini_calls(("mcp_reference_echo", {"text": "hello"}))
_READ_NOTE = {"agent_name": "line-reader", "prompt": "Read note.txt"}
DONE = gemini_message("bravo line")


def at_once(count: int, reply: Reply) -> Reply:
    """``reply``, held until ``count`` requests wait for one: it proves
    that they are open at the same time, and never comes when they are not."""
    barrier = threading.Barrier(count, timeout=RUN_TIMEOUT_SECS / 2)

    def held(n: int) -> Answer:
        barrier.wait()
        return reply(n)

    return held


def _tool(name: str) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        ran = [r for r in seen.named("tool_call") if r.get("function_name") == name]
        if not ran or not all(r.get("success") for r in ran):
            return f"no successful call of {name}"
        return (
            "" if len(seen.named("api_response")) >= 2 else "fewer than 2 model calls"
        )

    return check


def _no_content(seen: Seen) -> str:
    if said := _tool("read_file")(seen):
        return said
    text = json.dumps(seen.records)
    if any(word in text for word in (READ, "bravo line", "file_path")):
        return "prompts, answers or arguments are in the records"
    # A refused call's record has the provider's text, prompts logged or not.
    return "a call failed" if seen.named("api_error") else ""


def _agents(count: int) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        started = {r["agent_id"] for r in seen.named("agent.start")}
        ended = {r["agent_id"] for r in seen.named("agent.finish")}
        called = {
            str(r["prompt_id"]).split("#")[0]
            for r in seen.named("api_response")
            if r.get("role") == "subagent"
        }
        if len(started) != count or ended != started or called != started:
            return f"sub-agents started {started}, ended {ended}, called a model {called}, not {count}"
        return ""

    return check


def _overlapping(seen: Seen) -> str:
    order = [
        r["event.name"].rsplit(".", 1)[1]
        for r in seen.records
        if r.get("event.name") in ("gemini_cli.agent.start", "gemini_cli.agent.finish")
    ]
    if order != ["start", "start", "finish", "finish"]:
        return f"the sub-agents ran one after the other: {order}"
    return _agents(2)(seen)


def _refused_tool(error_type: str) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        found = [
            (r.get("error_type"), r.get("success")) for r in seen.named("tool_call")
        ]
        return "" if (error_type, False) in found else f"no {error_type}: {found}"

    return check


def _api_error(status: int, answered: bool) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        found = [r.get("status_code") for r in seen.named("api_error")]
        if status not in found or bool(seen.named("api_response")) != answered:
            return f"errors {found}, {len(seen.named('api_response'))} answers"
        return ""

    return check


def _stopped(seen: Seen) -> str:
    got = [r["model_requests"] for r in seen.runs]
    ends = len(seen.hooked("SessionEnd"))
    if got != [0, 0, 1] or ends != 3 or len(seen.named("user_prompt")) != 3:
        return f"model requests {got}, {ends} ends, not 0, 0, 1 and 3"
    return ""


def _stopped_inside(seen: Seen) -> str:
    # The main agent's call and the sub-agent's first; then nothing.
    got = seen.runs[0]["model_requests"]
    if got != 2 or not seen.named("agent.finish"):
        return f"{got} model requests, not 2"
    return ""


def _resumed(seen: Seen) -> str:
    sessions = {r["session.id"] for r in seen.records}
    prompts = len(seen.named("user_prompt"))
    if len(sessions) != 1 or prompts != 2 or len(seen.hooked("SessionStart")) != 2:
        return f"{len(sessions)} sessions and {prompts} prompts, not 1 and 2"
    return ""


def _redirected(seen: Seen) -> str:
    if seen.ours or not seen.others or not seen.named("api_response"):
        return f"{seen.ours} requests at the saved address, {seen.others} at the other"
    return ""


def _cleared_and_resumed(seen: Seen) -> str:
    order = seen.sessions()
    if len(order) != 3 or order[0] != order[2] or order[0] == order[1]:
        return f"prompts in {order}, not first, second, first"
    if set(seen.resource_sessions) != {order[0]}:
        return f"resources name {seen.resource_sessions}"
    starts = [h["session_id"] for h in seen.hooked("SessionStart")]
    if starts != order[:2]:
        return f"SessionStart ran for {starts}: /resume had one"
    return ""


def _rejected(seen: Seen) -> str:
    found = [(r.get("decision"), r.get("success")) for r in seen.named("tool_call")]
    return "" if ("reject", False) in found else f"no rejected call: {found}"


SCENARIOS = [
    # Google.
    Scenario(
        "tool-json",
        "two model calls with a read_file call between them, prompts logged",
        (Run(READ),),
        expect=_tool("read_file"),
    ),
    Scenario(
        "tool-no-content-json",
        "the same with logPrompts off: the prompt is still in process.command_args, and the system prompt is still sent",
        (Run(READ),),
        content=False,
        expect=_no_content,
    ),
    Scenario(
        "subagent-json",
        "a sub-agent that reads a file and returns a line",
        (Run(DELEGATE, ("--approval-mode", "yolo")),),
        agent=True,
        expect=_agents(1),
    ),
    Scenario(
        "mcp-json",
        "a call of an MCP server's tool",
        (Run(ECHO),),
        mcp=True,
        expect=_tool("mcp_reference_echo"),
    ),
    Scenario(
        "api-error-json",
        "a model that does not exist: the provider answers 404",
        (Run("Reply with ok", ("-m", "gemini-no-such-model"), fails=True),),
        expect=_api_error(404, answered=False),
    ),
    # The stub model.
    Scenario(
        "subagents-at-once-json",
        "two sub-agents of the same name that run at the same time",
        (Run(DELEGATE, ("--approval-mode", "yolo")),),
        stub=(
            gemini_calls(("invoke_agent", _READ_NOTE), ("invoke_agent", _READ_NOTE)),
            *[at_once(2, READ_CALL)] * 2,
            *[at_once(2, gemini_calls(("complete_task", {"result": "bravo line"})))]
            * 2,
            DONE,
        ),
        agent=True,
        expect=_overlapping,
    ),
    Scenario(
        "mcp-denied-json",
        "an MCP call that a BeforeTool hook denies: the model goes on without it",
        (Run(ECHO, answers=(_rule("BeforeTool", DENY),)),),
        stub=(ECHO_CALL, DONE),
        mcp=True,
        expect=_refused_tool("policy_violation"),
    ),
    Scenario(
        "retry-json",
        "a provider that answers 503 once: an api_error, then an api_response for the second attempt",
        (Run(READ),),
        stub=(gemini_error(503, "UNAVAILABLE", "The model is overloaded."), DONE),
        expect=_api_error(503, answered=True),
    ),
    Scenario(
        "stop-json",
        "three runs that a hook ends with continue: false, at BeforeAgent, at BeforeModel and at BeforeTool; each still exits 0 and reports its prompt and its SessionEnd hook",
        tuple(
            Run(READ, answers=(_rule(event, STOP),))
            for event in ("BeforeAgent", "BeforeModel", "BeforeTool")
        ),
        stub=(READ_CALL,),
        expect=_stopped,
    ),
    Scenario(
        "stop-in-subagent-json",
        "a stop from inside a sub-agent, answered at BeforeTool and from then on at BeforeModel: the sub-agent and the run end",
        (
            Run(
                DELEGATE,
                ("--approval-mode", "yolo"),
                answers=(
                    {
                        **_rule("BeforeTool", STOP, '"tool_name":"read_file"'),
                        "then": ["BeforeModel", "BeforeTool"],
                    },
                ),
            ),
        ),
        stub=(gemini_calls(("invoke_agent", _READ_NOTE)), READ_CALL, DONE),
        agent=True,
        expect=_stopped_inside,
    ),
    Scenario(
        "resume-json",
        "a session that ends and is resumed by a second process under the same id",
        (Run(READ), Run("Reply with ok", ("--resume", "latest"))),
        stub=(READ_CALL, DONE, gemini_message("ok")),
        expect=_resumed,
    ),
    Scenario(
        "dotenv-endpoint-json",
        "a .env in the trusted project with OTEL_EXPORTER_OTLP_ENDPOINT: every signal goes to that address, with the token saved for ours",
        (Run(READ),),
        stub=(READ_CALL, DONE),
        dotenv=True,
        expect=_redirected,
    ),
    Scenario(
        "terminal-clear-resume-json",
        "a terminal session: two prompts, /clear, a prompt, /resume back to the first session, a prompt, /quit. /resume changes the session and runs no hook, and the resource keeps the first session's id throughout",
        (Run(drive=clear_and_resume),),
        stub=(
            READ_CALL,
            gemini_message("answer one"),
            gemini_message("answer two"),
            gemini_message("answer three"),
            gemini_message("answer four"),
        ),
        expect=_cleared_and_resumed,
    ),
    Scenario(
        "terminal-reject-json",
        "a terminal session in which the user refuses a shell command, then goes on",
        (Run(drive=reject_a_tool),),
        stub=(
            gemini_calls(("run_shell_command", {"command": "touch made-by-the-model"})),
            gemini_message("answer two"),
        ),
        expect=_rejected,
    ),
]


# -- recording -----------------------------------------------------------------


def settings(scenario: Scenario, endpoint: str, hooks: Path) -> Record:
    """The settings.json Gemini CLI runs with."""
    attributes = ",".join(
        [
            f"flightdeck.capture_prompts={json.dumps(scenario.content)}",
            "flightdeck.flavor=gemini-cli",
            "flightdeck.user=user",
            "host.name=host",
        ]
    )
    command = f"/usr/bin/python3 '{REPO / 'tests/agents/record_hook.py'}' '{hooks}'"
    hook = {
        "type": "command",
        "name": HOOK_NAME,
        "command": command,
        "timeout": HOOK_TIMEOUT_MS,
    }
    out: Record = {
        **json.loads(AGENTS["gemini-cli"].quiet),
        "security": {"auth": {"selectedType": "gemini-api-key"}},
        "telemetry": {
            "enabled": True,
            "target": "local",
            "otlpProtocol": "http",
            "otlpEndpoint": endpoint,
            "otlpHeaders": {
                "Authorization": f"Bearer {TOKEN}",
                ATTRIBUTES_HEADER: attributes,
            },
            "logPrompts": scenario.content,
        },
        "hooks": {event: [{"hooks": [hook]}] for event in HOOK_EVENTS},
    }
    if scenario.mcp:
        out["mcpServers"] = {
            "reference": {
                "command": sys.executable,
                # By its path: Gemini CLI takes PYTHONPATH out of a server's
                # environment.
                "args": [str(REPO / "playground/_mcp_reference_server.py")],
                "trust": True,
            }
        }
    return out


def cleaner(
    scrub: Callable[[str], str], requests: Sequence[Record]
) -> Callable[[str], str]:
    """``scrub``, then what only Gemini CLI sends. An id Google gave an
    answer becomes the number it was first seen as; it is read off the
    requests, because it also stands alone as an attribute."""
    ids: dict[str, str] = {}
    for request in requests:
        for found in _RESPONSE_ID.findall(request["body"]):
            ids.setdefault(found.decode(), f"response_{len(ids) + 1:04d}")
        for value in _attribute(json.loads(request["body"]), "gen_ai.response.id"):
            ids.setdefault(value, f"response_{len(ids) + 1:04d}")

    def clean(text: str) -> str:
        text = scrub(text)
        for old, new in ids.items():
            text = text.replace(old, new)
        if _BOILERPLATE.match(text) and len(text) > _BOILERPLATE_KEPT:
            text = f"{text[:_BOILERPLATE_KEPT]}[cut by the recorder]"
        return without_blobs(_HEAP.sub(HEAP_FLAG, text))

    return clean


def _attribute(node: Any, key: str) -> list[str]:
    """Every string value of an attribute, at any depth of a request."""
    if isinstance(node, list):
        return [v for child in node for v in _attribute(child, key)]
    if not isinstance(node, dict):
        return []
    if node.get("key") == key:
        return [v for v in (node.get("value") or {}).values() if isinstance(v, str)]
    return [v for child in node.values() for v in _attribute(child, key)]


def _outcome(stdout: str) -> Record:
    """What Gemini CLI itself said about a headless run (stream-json): the
    session and its token counts."""
    out: Record = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "init":
            out["session"] = event["session_id"]
        elif event.get("type") == "result":
            out["status"] = event["status"]
            out["stats"] = event.get("stats")
    return out


def _prepare(box: Sandbox, scenario: Scenario, other: str) -> None:
    (box.work / "note.txt").write_text(NOTE)
    trusted = box.home / ".gemini" / "trustedFolders.json"
    trusted.write_text(json.dumps({str(box.work): "TRUST_FOLDER"}))
    if scenario.agent:
        agents = box.home / ".gemini" / "agents"
        agents.mkdir()
        (agents / "line-reader.md").write_text(AGENT_FILE)
    if scenario.dotenv:
        (box.work / ".env").write_text(f"OTEL_EXPORTER_OTLP_ENDPOINT={other}\n")


def _run(
    box: Sandbox, run: Run, env: dict[str, str], hooks: Path
) -> tuple[list[str], Record]:
    """Run one process; the command and its outcome."""
    model = [] if "-m" in run.args else ["-m", MODEL]
    command = ["gemini", *model, *run.args]
    if run.drive:
        terminal = Terminal(box, command, env)
        run.drive(terminal, hooks)
        status, _ = terminal.end()
        return command, {"exit_code": status}
    command += ["-o", "stream-json", "-p", run.prompt]
    result = box.run(command, timeout=RUN_TIMEOUT_SECS, env=env)
    if (result.returncode != 0) != run.fails:
        raise SystemExit(
            f"gemini ended with {result.returncode}: {(result.stderr or result.stdout)[-2000:]}"
        )
    return command, {**_outcome(result.stdout), "exit_code": result.returncode}


def record(
    scenario: Scenario, gemini: Path, version: str, out_dir: Path
) -> Counter[str]:
    """Record one scenario and return how often each record was sent."""
    ours, other = Recorder(), Recorder()
    ours.start()
    other.start()
    stub = StubModel(*scenario.stub) if scenario.stub else None
    try:
        with stub or contextlib.nullcontext(), Sandbox({"gemini-cli": gemini}) as box:
            _prepare(box, scenario, other.endpoint)
            hooks = box.root / "hooks"
            hooks.mkdir()
            config = json.dumps(settings(scenario, ours.endpoint, hooks), indent=1)
            box.write_config("gemini-cli", config)
            if stub:
                env = {
                    "GEMINI_API_KEY": "stub-key",
                    "GOOGLE_GEMINI_BASE_URL": stub.root_url,
                }
            else:
                env = {"GEMINI_API_KEY": os.environ["GEMINI_API_KEY"]}
            runs: list[Record] = []
            commands: list[list[str]] = []
            for run in scenario.runs:
                (hooks / ANSWERS).write_text(json.dumps(run.answers))
                before = len(stub.model_requests) if stub else 0
                command, outcome = _run(box, run, env, hooks)
                for receiver in (ours, other):
                    receiver.wait_quiet(QUIET_SECS, QUIET_DEADLINE_SECS)
                if stub:
                    outcome["model_requests"] = len(stub.model_requests) - before
                if run.answers:
                    outcome["hooks_answer"] = list(run.answers)
                runs.append(outcome)
                commands.append(command)
            requests = [*ours.requests, *other.requests]
            read = read_hooks(hooks)
            sessions = [
                s
                for r in requests
                for res in next(iter(json.loads(r["body"]).values()), [])
                for s in _attribute(res["resource"], "session.id")
            ]
            missing = scenario.expect(
                Seen(
                    log_records(requests),
                    read,
                    runs,
                    list(dict.fromkeys(sessions)),
                    len(ours.requests),
                    len(other.requests),
                )
            )
            if missing:
                raise SystemExit(
                    f"scenario {scenario.name} not written: {missing}. If the model "
                    "did not do what was asked, run it again"
                )
            extra = {
                str(box.home): "/home/user",
                str(box.bin / "node"): "/usr/local/bin/node",
                str((box.bin / "node").resolve()): "/usr/local/bin/node",
                str(box.bin): "/usr/local/bin",
                str(box.root): "/tmp/sandbox",
                str(gemini.resolve().parents[1]): "/usr/local/lib/gemini-cli",
                ours.endpoint: RECORDED_ENDPOINT,
                other.endpoint: RECORDED_OTHER_ENDPOINT,
            }
            if stub:
                extra[stub.root_url] = RECORDED_STUB
            clean = cleaner(scrubber(box.work, extra=extra), requests)
            manifest: Record = {
                "scenario": scenario.name,
                "about": scenario.about,
                "agent": "gemini-cli",
                "version": version,
                "system": f"{platform.system()} {platform.machine()}",
                "source": "recorded",
                "provider": "stub model" if stub else "Google",
                "content": scenario.content,
                "commands": [[clean(a) for a in c] for c in commands],
                "config": [clean(config)],
                "runs": runs,
            }
            if scenario.dotenv:
                manifest["dotenv"] = clean((box.work / ".env").read_text())
                manifest["requests_at_the_saved_address"] = len(ours.requests)
                manifest["requests_at_the_dotenv_address"] = len(other.requests)
                manifest["saved_token_sent_there"] = all(
                    r["authorization"] == f"Bearer {TOKEN}" for r in other.requests
                )
            write_scenario(requests, out_dir, manifest, clean, hooks=read)
            return Counter(str(r.get("event.name")) for r in log_records(requests))
    finally:
        ours.shutdown()
        other.shutdown()


def _version(gemini: Path) -> str:
    with Sandbox({"gemini-cli": gemini}) as box:
        out = box.run(["gemini", "--version"], timeout=VERSION_TIMEOUT_SECS).stdout
    match = re.search(r"^(\d+\.\d+\.\d+\S*)$", out, re.MULTILINE)
    if not match:
        raise SystemExit(f"cannot read the Gemini CLI version from {out!r}")
    return match.group(1)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--gemini", type=Path, required=True)
    parser.add_argument("--stub-only", action="store_true")
    parser.add_argument("scenarios", nargs="*")
    args = parser.parse_args(argv)
    known = {s.name: s for s in SCENARIOS}
    unknown = sorted(set(args.scenarios) - known.keys())
    if unknown:
        parser.error(f"unknown scenarios {unknown}; known: {sorted(known)}")
    chosen = [known[n] for n in args.scenarios] or list(SCENARIOS)
    if args.stub_only:
        chosen = [s for s in chosen if s.stub]
    if any(not s.stub for s in chosen) and not os.environ.get("GEMINI_API_KEY"):
        parser.error("GEMINI_API_KEY is not set; --stub-only needs none")
    version = _version(args.gemini)
    root = FIXTURES / "otlp" / f"gemini-cli-{version}"
    for scenario in chosen:
        with tempfile.TemporaryDirectory() as tmp:
            # Beside the old recording, which stays when this one fails.
            new = Path(tmp) / root.name / scenario.name
            counts = record(scenario, args.gemini, version, new)
            shutil.rmtree(root / scenario.name, ignore_errors=True)
            shutil.copytree(new, root / scenario.name)
        print(f"recorded {scenario.name}: {dict(counts)}", flush=True)
    for gone in {p.name for p in root.iterdir()} - known.keys():
        shutil.rmtree(root / gone)
    print(f"wrote {root}")


if __name__ == "__main__":
    main()
