"""Record what OpenCode gives a plugin: its events, its hooks and its answers.

    python tests/agents/record_opencode.py --opencode <program> [scenario ...]

``--opencode`` is the program of the version to record, installed into a
folder of its own:

    npm install --prefix ~/.cache/fd-opencode --ignore-scripts @opencode/cli-linux-x64@<version>
    # then --opencode ~/.cache/fd-opencode/node_modules/@opencode/cli-linux-x64/bin/opencode

OpenCode 1 is the package ``opencode-linux-x64``, its program in ``bin/`` too.

Each scenario runs the real OpenCode in the agent sandbox (sandbox.py)
with a throwaway home and the recorder plugin
(plugin/tests/tools/opencode-recorder/recorder.js) in its plugin folder, and
writes what the plugin was given, scrubbed, to
``tests/fixtures/agents/opencode-<version>/<scenario>/``. Without names it
records every scenario of that version (``SCENARIOS``).

The scenarios marked "a provider" make a few short model calls with
``ANTHROPIC_API_KEY`` or ``OPENAI_API_KEY``, which only that one process
gets. The others run against stub_model.py and need no key (``--stub-only``
records just those). Run it by hand, never in CI. The first start of
OpenCode 1 in a new home takes over a minute: it installs a package of its
own when any plugin is there.

A scenario states what its recording must show and is not written when the
run did not show it. A model does not always do as asked: run it again.

Needs ``opentelemetry-proto`` (for the scrubbing it shares with the other
recorders) and ``mcp``: the environment of the sensor's dev dependencies has
both.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# This file is run as a script; its neighbours and tests/otlp are not on
# the path then.
sys.path[:0] = [
    str(Path(__file__).resolve().parents[1]),
    str(Path(__file__).resolve().parents[1] / "otlp"),
]
from agents.sandbox import Sandbox  # noqa: E402
from agents.stub_model import (  # noqa: E402
    Answering,
    FromRequest,
    Reply,
    StubModel,
    chat_calls,
    chat_message,
    http_error,
)
from fixture_checks import (  # noqa: E402
    FIXTURES,
    directory_problems,
    manifest_problems,
)
from recorder import (  # noqa: E402
    REPO,
    machine_values,
    scrubber,
    secret_values,
    without_blobs,
    without_provider_ids,
)

RECORDER = REPO / "plugin/tests/tools/opencode-recorder/recorder.js"
RECORDS = "records.jsonl"
# The cheapest models that show the behaviours recorded with a provider.
ANTHROPIC = "anthropic/claude-haiku-4-5"
OPENAI = "openai/gpt-5.4-mini"
KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
STUB = "stub/tiny"
# A second model of the stub provider, to switch to.
STUB_OTHER = "small"
# OpenCode 1 installs its own npm package at the first start with a plugin,
# which took 79 seconds here and longer without the registry.
RUN_TIMEOUT_SECS = 300.0
VERSION_TIMEOUT_SECS = 30.0
# How long a server may take to say where it listens, or to end.
SERVER_TIMEOUT_SECS = 30.0
POLL_SECS = 0.05
# What the recorded addresses are replaced by.
RECORDED_STUB = "http://127.0.0.1:8080"
RECORDED_SERVER = "http://127.0.0.1:4096"
# Values planted in the configuration of the MCP servers, so that a test can
# show that no event repeats them.
PLANTED = {
    "env": "planted-environment-value",
    "header": "planted-header-value",
    "query": "planted-query-value",
}
REFUSED = "Flightdeck: refused for the recording"
STOPPED = "Flightdeck: stopped for the recording"

NOTES = "alpha line one\nbeta line two\ngamma line three\n"
READ = "Read the file notes.txt and tell me its second line, nothing else."
OK = "Reply with the single word ok"
# A session named beforehand, so that a second run can go on with it.
RESUMED = "ses_d52e00000ffeRecordedTwice0001"
# On a free port: the default one may be a developer's own OpenCode.
SERVE = ("opencode", "serve", "--port", "0")

Record = dict[str, Any]

# What stands for OpenCode's own words to the model: its system prompts, what
# its tools are for, and what it tells the model of a sub-agent at work. None
# of it is part of what is tested.
DROPPED = "[dropped by the recorder]"
_MODEL_HOOKS = {f"session.{h}" for h in ("context", "compaction", "generate", "title")}
_AT_WORK = re.compile(
    r"(The subagent is working in the background \(sessionID: \w+\)\.).*", re.DOTALL
)


def _match(record: Record, kind: str, name: str) -> bool:
    return bool(record["kind"] == kind and record["name"] == name)


class Seen(list[Record]):
    """The records of a run so far."""

    def of(self, kind: str, name: str) -> list[Record]:
        return [r for r in self if _match(r, kind, name)]

    def count(self, what: str) -> int:  # type: ignore[override]
        kind, name = what.split(" ", 1)
        return len(self.of(kind, name))


@dataclass
class Live:
    """A run in progress, for what a scenario does while it goes on."""

    seen: Seen
    plugin: Path
    gate: threading.Event


@dataclass(frozen=True)
class Scenario:
    name: str
    about: str
    versions: tuple[str, ...]
    # The arguments of each `opencode run`, and the folder it runs in.
    runs: tuple[tuple[str, ...], ...] = ((READ,),)
    folders: tuple[str, ...] = ("work",)
    model: str = STUB
    # The stub's answers; none means a provider.
    stub: tuple[Reply, ...] = ()
    # The scripts of its sub-agents, by a text of their first prompt.
    agents: dict[str, tuple[Reply, ...]] = field(default_factory=dict)
    acts: tuple[Record, ...] = ()
    servers: tuple[str, ...] = ()
    # The context window of the stub's models.
    context: int = 100_000
    # OpenCode 2: what the run may do beside reading notes.txt.
    allow: tuple[str, ...] = ()
    # Whether `opencode run` ends with an error; None when either may happen.
    fails: bool | None = False
    # One server for every run, ended once this many of a record were seen.
    serve_until: tuple[str, int] | None = None
    during: Callable[[Live], None] | None = None
    # What must be there, as "<kind> <name>" -> the least number.
    shows: dict[str, int] = field(default_factory=dict)
    expect: Callable[[Seen], str] = field(default=lambda seen: "")


V1, V20, V23, V26 = "1.19.6", "2.0.32", "2.3.2", "2.6.7"
STEP = "event session.step.ended"
CALLED = "event session.tool.called"
FAILED = "event session.execution.failed"
INTERRUPTED = "event session.execution.interrupted"
# Released by a scenario's ``during``, or when its run is over.
GATE = threading.Event()

read_notes = chat_calls(("read", {"path": "notes.txt"}))
second_line = chat_message("beta ", "line two")


def _subagent(prompt: str, agent: str = "general") -> Answering:
    """A sub-agent started with a prompt that names its script in the stub."""
    return chat_calls(
        ("subagent", {"agent": agent, "description": "say ok", "prompt": prompt})
    )


def _again(body: Any) -> Answering:
    """The sub-agent of an earlier answer, called once more."""
    child = re.search(r"sessionID: (ses_\w+)", json.dumps(body))
    if not child:
        return http_error(400, "no sub-agent in the request")
    return chat_calls(
        (
            "subagent",
            {
                "agent": "general",
                "description": "say it again",
                "prompt": "Say it again",
                "sessionID": child.group(1),
            },
        )
    )


def _code(namespace: str) -> str:
    return (
        f'const [a, b] = await Promise.all([tools["{namespace}"].echo({{ text: "one" }}), '
        f'tools["{namespace}"].echo({{ text: "two" }})]);\nreturn [a, b];'
    )


code_mode = chat_calls(
    ("execute", {"code": _code("demo_srv")}), ("read", {"path": "notes.txt"})
)


def _reload(live: Live) -> None:
    """Replace the plugin in the middle of an answer, and let the answer go
    on once the new copy has started."""
    if live.gate.is_set():
        return
    setups = live.seen.count("setup setup")
    old = RECORDER.read_text()
    if setups == 1 and live.seen.count("event session.text.started"):
        if live.plugin.read_text() == old:
            copy = live.plugin.with_suffix(".new")
            copy.write_text(old + "// a newer copy\n")
            copy.replace(live.plugin)
    elif setups > 1 and live.seen[-1]["inst"] > 0:
        live.gate.set()


def _connected(live: Live) -> None:
    """Let the first step end once the MCP server is there."""
    if live.seen.count("event mcp.resources.changed"):
        live.gate.set()


def _one_error(seen: Seen) -> str:
    return "a step started" if seen.count("event session.step.started") else ""


def _child(seen: Seen) -> str:
    parents = [
        r
        for r in seen.of("event", "session.created")
        if (r["data"].get("data") or r["data"].get("properties") or {})
        .get("info", r["data"].get("data") or {})
        .get("parentID")
    ]
    return "" if parents else "no session with a parent"


def _grandchild(seen: Seen) -> str:
    parent = {
        r["data"]["data"]["sessionID"]: r["data"]["data"].get("parentID")
        for r in seen.of("event", "session.created")
    }
    return "" if any(parent.get(p) for p in parent.values()) else "no grandchild"


def _twice(seen: Seen) -> str:
    runs = Counter(
        r["data"]["data"]["sessionID"]
        for r in seen.of("event", "session.execution.succeeded")
    )
    children = {
        r["data"]["data"]["sessionID"]
        for r in seen.of("event", "session.created")
        if r["data"]["data"].get("parentID")
    }
    ran = [runs[c] for c in children]
    return "" if ran == [2] else f"sub-agents that ran {ran} times, not one twice"


def _child_stopped(seen: Seen) -> str:
    children = {
        r["data"]["data"]["sessionID"]
        for r in seen.of("event", "session.created")
        if r["data"]["data"].get("parentID")
    }
    stopped = {
        r["data"]["data"]["sessionID"]
        for r in seen.of("event", "session.execution.interrupted")
    }
    return "" if children & stopped else "no sub-agent was interrupted"


def _cut_short(seen: Seen) -> str:
    after = {r["data"]["event"]["tool"] for r in seen.of("hook", "tool.execute.after")}
    return "" if after == {"execute"} else f"calls that ended: {sorted(after)}"


def _reasoned(seen: Seen) -> str:
    text = json.dumps(seen)
    found = {int(n) for n in re.findall(r'"reasoning": (\d+)', text)}
    return "" if max(found, default=0) > 0 else "no reasoning tokens"


def _two_folders(seen: Seen) -> str:
    instances = {r["inst"] for r in seen.of("event", "session.execution.succeeded")}
    return "" if len(instances) > 1 else "one instance saw the events, not two"


def _ahead(seen: Seen) -> str:
    """Whether the compaction's tokens were in the total before it began."""
    ((start, *_), (end, *_)) = (
        seen.of("event", f"session.compaction.{what}") for what in ("started", "ended")
    )
    during = [
        r
        for r in seen.of("event", "session.usage.updated")
        if start["n"] < r["n"] < end["n"]
    ]
    if start["data"]["data"]["reason"] != "auto":
        return "a compaction that was asked for"
    return "the total moved during the compaction" if during else ""


SCENARIOS = [
    # A provider.
    Scenario(
        "read-file",
        "two model calls with one built-in tool between them, and the call for the title",
        (V1, V26),
        model=ANTHROPIC,
        shows={"hook tool.execute.before": 1},
    ),
    Scenario(
        "reasoning",
        "one model call with reasoning tokens, at the variant `high`",
        (V1, V26),
        runs=(("--variant", "high", "What is 17 * 23? Reply with the number only."),),
        model=OPENAI,
        expect=_reasoned,
    ),
    Scenario(
        "subagent",
        "a session that starts one sub-agent, which answers it",
        (V26,),
        runs=(
            (
                "Start exactly one general sub-agent whose whole task is: reply with the single word ok. Do nothing else yourself. When it has answered, reply with the single word done.",
            ),
        ),
        model=ANTHROPIC,
        allow=("subagent",),
        expect=_child,
        shows={"event session.execution.succeeded": 2},
    ),
    # The stub model.
    Scenario(
        "subagent",
        "a session that starts one sub-agent, which answers it, on a version that reports no first token",
        (V20,),
        runs=(("go",),),
        stub=(
            _subagent("Reply with ok"),
            chat_message("started"),
            chat_message("done"),
        ),
        agents={"Reply with ok": (chat_message("ok"),)},
        allow=("subagent",),
        expect=_child,
        shows={"event session.execution.succeeded": 2},
    ),
    Scenario(
        "subagent-nested",
        "a sub-agent that starts a sub-agent of its own, whose result wakes it",
        (V26,),
        runs=(("go",),),
        stub=(
            _subagent("The outer task"),
            chat_message("started"),
            chat_message("done"),
        ),
        agents={
            "The outer task": (
                _subagent("The inner task"),
                chat_message("inner started"),
                chat_message("outer done"),
            ),
            "The inner task": (chat_message("inner done"),),
        },
        allow=("subagent",),
        expect=_grandchild,
        shows={"event session.execution.succeeded": 3},
    ),
    Scenario(
        "subagent-twice",
        "a sub-agent that is called again once it has answered: one session, two runs",
        (V26,),
        runs=(("go",),),
        stub=(
            _subagent("The first task"),
            chat_message("started"),
            FromRequest(_again),
            chat_message("started again"),
            chat_message("done"),
        ),
        agents={"The first task": (chat_message("first"), chat_message("second"))},
        allow=("subagent",),
        expect=_twice,
    ),
    Scenario(
        "mcp-asked",
        "a plugin that turns the permission of two MCP calls inside one `execute` into questions, "
        "which `--auto` answers `once`: a question names the `execute`, not the call",
        (V26,),
        runs=(("--auto", "go"),),
        stub=(
            chat_calls(("execute", {"code": _code("demo_srv")})),
            chat_message("done"),
        ),
        servers=("demo.srv",),
        allow=("execute", "*echo"),
        acts=(
            {
                "on": "hook permission.evaluate",
                "do": "decide",
                "effect": "ask",
                "message": REFUSED,
                "tool": "echo",
                "always": True,
            },
        ),
        shows={"event permission.replied": 2, "hook tool.execute.after": 3},
    ),
    Scenario(
        "mcp-asked-rejected",
        "the same without `--auto`: `opencode run` answers `reject`, and the calls end before the answers are seen",
        (V26,),
        runs=(("go",),),
        stub=(
            chat_calls(("execute", {"code": _code("demo_srv")})),
            chat_message("done"),
        ),
        servers=("demo.srv",),
        allow=("execute", "*echo"),
        acts=(
            {
                "on": "hook permission.evaluate",
                "do": "decide",
                "effect": "ask",
                "message": REFUSED,
                "tool": "echo",
                "always": True,
            },
        ),
        shows={"event permission.replied": 2, "hook tool.execute.after": 3},
    ),
    Scenario(
        "mcp-cut-short",
        "a plugin that refuses the first of two MCP calls inside one `execute`: the script ends, "
        "which cuts the second one short, and neither has a `tool.execute.after`",
        (V26,),
        runs=(("go",),),
        stub=(
            chat_calls(("execute", {"code": _code("demo_srv")})),
            chat_message("done"),
        ),
        servers=("demo.srv",),
        allow=("execute", "*echo"),
        acts=(
            {
                "on": "hook tool.execute.before",
                "do": "throw",
                "tool": "echo",
                "message": REFUSED,
            },
        ),
        shows={"act throw": 1, "hook tool.execute.before": 3},
        expect=_cut_short,
    ),
    Scenario(
        "subagent-stopped",
        "a sub-agent interrupted in the middle of its answer",
        (V26,),
        runs=(("go",),),
        stub=(
            _subagent("The held task"),
            chat_message("started"),
            chat_message("done"),
        ),
        agents={"The held task": (chat_message("start ", "end", held=GATE),)},
        allow=("subagent",),
        # The first text is the outer session's, which may be over by then.
        acts=({"on": "event session.text.started", "do": "interrupt", "always": True},),
        fails=None,
        expect=_child_stopped,
        shows={INTERRUPTED: 1},
    ),
    Scenario(
        "subagent",
        "a session that starts one sub-agent, which answers it",
        (V1,),
        runs=(("go",),),
        stub=(
            chat_calls(
                (
                    "task",
                    {
                        "description": "say ok",
                        "prompt": "Reply with the single word ok",
                        "subagent_type": "general",
                    },
                )
            ),
            chat_message("ok"),
            chat_message("done"),
        ),
        expect=_child,
        shows={"event session.idle": 2},
    ),
    Scenario(
        "read-file",
        "two model calls with one built-in tool between them, on a version that reports no first token",
        (V20,),
        stub=(read_notes, second_line),
        shows={STEP: 2},
    ),
    Scenario(
        "prompt",
        "one model call without a tool, and the call for the title",
        (V26,),
        runs=((OK,),),
        stub=(chat_message("ok"),),
        shows={STEP: 1, "hook session.title": 1},
    ),
    Scenario(
        "retry",
        "a provider that answers HTTP 500 once and then normally",
        (V26,),
        runs=((OK,),),
        stub=(http_error(500, "stub error text"), chat_message("ok")),
        shows={"event session.retry.scheduled": 1, STEP: 1},
    ),
    Scenario(
        "auth-error",
        "a key the provider refuses with HTTP 401",
        (V26,),
        runs=((OK,),),
        stub=(http_error(401, "stub error text"),),
        fails=True,
        shows={"event session.step.failed": 1, FAILED: 1},
    ),
    Scenario(
        "auth-error",
        "a key the provider refuses with HTTP 401: the session and its message both say so",
        (V1,),
        runs=((OK,),),
        stub=(http_error(401, "stub error text"),),
        fails=True,
        shows={"event session.error": 1},
    ),
    Scenario(
        "no-route",
        "a model the provider does not have: the run fails before its first step",
        (V26,),
        runs=((OK,),),
        model="stub/no-such-model",
        stub=(chat_message("ok"),),
        fails=True,
        shows={FAILED: 1},
        expect=_one_error,
    ),
    Scenario(
        "mcp-code-mode",
        "an MCP tool called twice inside one `execute` call, beside a call of a built-in tool; "
        "the server is configured as `demo.srv`, and a second one is turned off",
        (V23, V26),
        runs=(("go",),),
        stub=(code_mode, chat_message("done")),
        servers=("demo.srv",),
        allow=("execute", "*echo"),
        shows={"hook tool.execute.after": 4},
    ),
    Scenario(
        "mcp-code-mode",
        "the same after two steps in which the server gets ready: this version does not wait for it. "
        "Every call inside `execute` has the id of the `execute` itself",
        (V20,),
        runs=(("go",),),
        stub=(
            chat_calls(("read", {"path": "notes.txt"}), held=GATE),
            # The tools are in Code Mode's catalogue one step after that.
            read_notes,
            code_mode,
            chat_message("done"),
        ),
        servers=("demo.srv",),
        allow=("execute", "*echo"),
        during=_connected,
        shows={"hook tool.execute.after": 6},
    ),
    Scenario(
        "mcp-direct",
        "the same MCP tool called directly, because Code Mode is denied",
        (V26,),
        runs=(("go",),),
        stub=(chat_calls(("demo_srv_echo", {"text": "one"})), chat_message("done")),
        servers=("demo.srv",),
        allow=("*echo",),
        shows={"hook tool.execute.after": 1, "event session.tool.success": 1},
    ),
    Scenario(
        "mcp-direct",
        "an MCP tool of a server configured as `demo.srv`, beside one that is turned off",
        (V1,),
        runs=(("go",),),
        stub=(chat_calls(("demo_srv_echo", {"text": "one"})), chat_message("done")),
        servers=("demo.srv",),
        shows={"hook tool.execute.after": 1, "hook config": 1},
    ),
    Scenario(
        "mcp-one-namespace",
        "`demo.srv` and `demo_srv`, two servers whose tools get one and the same name",
        (V26,),
        runs=(("go",),),
        stub=(
            chat_calls(("execute", {"code": _code("demo_srv")})),
            chat_message("done"),
        ),
        servers=("demo.srv", "demo_srv"),
        allow=("execute", "*echo"),
        shows={"hook tool.execute.after": 3},
    ),
    Scenario(
        "mcp-refused",
        "a plugin that throws in `tool.execute.before`: the model gets the message",
        (V26,),
        runs=(("go",),),
        stub=(chat_calls(("demo_srv_echo", {"text": "one"})), chat_message("done")),
        servers=("demo.srv",),
        allow=("*echo",),
        acts=(
            {
                "on": "hook tool.execute.before",
                "do": "throw",
                "tool": "echo",
                "message": REFUSED,
            },
        ),
        shows={"act throw": 1, "event session.tool.failed": 1, STEP: 2},
    ),
    Scenario(
        "mcp-refused",
        "a plugin that throws in `tool.execute.before`: the model gets the message",
        (V1,),
        runs=(("go",),),
        stub=(chat_calls(("demo_srv_echo", {"text": "one"})), chat_message("done")),
        servers=("demo.srv",),
        acts=(
            {
                "on": "hook tool.execute.before",
                "do": "throw",
                "tool": "echo",
                "message": REFUSED,
            },
        ),
        shows={"act throw": 1, "event session.idle": 1},
    ),
    Scenario(
        "permission-asked-auto",
        "a plugin that turns a permission into a question, which `--auto` answers `once`",
        (V26,),
        runs=(("--auto", READ),),
        stub=(read_notes, second_line),
        acts=(
            {
                "on": "hook permission.evaluate",
                "do": "decide",
                "effect": "ask",
                "message": REFUSED,
            },
        ),
        shows={"event permission.asked": 1, "event permission.replied": 1, STEP: 2},
    ),
    Scenario(
        "permission-asked-rejected",
        "the same without `--auto`: `opencode run` answers `reject`, and the model goes on without the tool",
        (V26,),
        stub=(read_notes, second_line),
        acts=(
            {
                "on": "hook permission.evaluate",
                "do": "decide",
                "effect": "ask",
                "message": REFUSED,
            },
        ),
        shows={"event permission.asked": 1, "event permission.replied": 1, STEP: 2},
    ),
    Scenario(
        "stop-in-answer",
        "a run interrupted in the middle of an answer: its step has no tokens",
        (V26,),
        runs=((OK,),),
        stub=(chat_message("start ", "end", held=GATE),),
        acts=({"on": "event session.text.started", "do": "interrupt"},),
        fails=True,
        shows={
            "act session.interrupt": 1,
            "event session.step.failed": 1,
            INTERRUPTED: 1,
        },
    ),
    Scenario(
        "stop-in-tool",
        "a run interrupted from the hook of its tool, which refuses the tool too: the step's tokens come after the interrupt",
        (V26,),
        stub=(read_notes, second_line),
        acts=(
            {"on": "hook tool.execute.before", "do": "interrupt"},
            {"on": "hook tool.execute.before", "do": "throw", "message": STOPPED},
        ),
        fails=True,
        shows={
            "act session.interrupt": 1,
            "event session.step.failed": 1,
            INTERRUPTED: 1,
        },
    ),
    Scenario(
        "stop-in-context",
        "a plugin that throws in the `context` and `title` hooks: the run ends before any model call",
        (V26,),
        runs=((OK,),),
        stub=(chat_message("ok"),),
        acts=tuple(
            {
                "on": f"hook session.{h}",
                "do": "throw",
                "always": True,
                "message": STOPPED,
            }
            for h in ("context", "title")
        ),
        fails=True,
        shows={"act throw": 2, FAILED: 1},
        expect=_one_error,
    ),
    Scenario(
        "stop-in-params",
        "a plugin that throws in `chat.params`, for every agent: the run ends before any model call",
        (V1,),
        runs=((OK,),),
        stub=(chat_message("ok"),),
        acts=(
            {
                "on": "hook chat.params",
                "do": "throw",
                "always": True,
                "message": STOPPED,
            },
        ),
        fails=True,
        shows={"act throw": 1, "event session.error": 1},
    ),
    Scenario(
        "stop-in-compaction",
        "a plugin that throws in the `compaction` hook: the totals do not move",
        (V26,),
        runs=((OK,),),
        stub=(chat_message("ok"),),
        acts=(
            {"on": "event session.execution.succeeded", "do": "compact"},
            {"on": "hook session.compaction", "do": "throw", "message": STOPPED},
        ),
        serve_until=(FAILED, 1),
        shows={"act throw": 1, "event session.compaction.failed": 1},
    ),
    Scenario(
        "compaction-and-delete",
        "a session that is compacted by hand and then deleted",
        (V26,),
        runs=((OK,),),
        stub=(chat_message("ok"), chat_message("## Objective\n- Say ok")),
        acts=(
            {"on": "event session.execution.succeeded", "do": "compact"},
            {"on": "event session.compaction.ended", "do": "remove"},
        ),
        # The client may still be asking for the session when it is gone.
        fails=None,
        serve_until=("event session.deleted", 1),
        shows={"event session.compaction.ended": 1},
    ),
    Scenario(
        "background-compaction",
        "a session whose context is nearly full: OpenCode makes the summary after the first prompt, "
        "and compacts with it at the second",
        (V26,),
        runs=(("--session", RESUMED, OK), ("--session", RESUMED, OK)),
        folders=("work", "work"),
        stub=(
            chat_message("ok", more_input=45_000),
            chat_message("## Objective\n- Say ok"),
            chat_message("ok"),
        ),
        # Room for the first prompt with OpenCode's own instructions, and
        # none for the second.
        context=50_000,
        serve_until=("event session.execution.succeeded", 2),
        shows={
            "event session.compaction.started": 1,
            "event session.compaction.ended": 1,
            STEP: 2,
        },
        expect=_ahead,
    ),
    Scenario(
        "archived",
        "a session that is archived, and then goes on with a second prompt",
        (V26,),
        runs=(("--session", RESUMED, OK), ("--session", RESUMED, OK)),
        folders=("work", "work"),
        stub=(chat_message("ok"), chat_message("ok")),
        acts=({"on": "event session.execution.succeeded", "do": "archive"},),
        serve_until=("event session.execution.succeeded", 2),
        shows={"event session.archived": 1, STEP: 2},
    ),
    Scenario(
        "moved",
        "a session that is moved to another folder and goes on there: that folder's instance gets its hooks",
        (V26,),
        runs=(("--session", RESUMED, OK), ("--session", RESUMED, OK)),
        folders=("work", "other"),
        stub=(chat_message("ok"), chat_message("ok")),
        acts=(
            {
                "on": "event session.execution.succeeded",
                "do": "move",
                "folder": "other",
            },
        ),
        serve_until=("event session.execution.succeeded", 3),
        shows={"event session.moved": 1, "setup setup": 2},
        expect=_two_folders,
    ),
    Scenario(
        "switch-model",
        "a plugin that switches the model in the middle of a run: the next step uses it",
        (V26,),
        stub=(read_notes, second_line),
        acts=(
            {
                "on": "event session.tool.called",
                "do": "switchModel",
                "model": {"providerID": "stub", "id": STUB_OTHER},
            },
        ),
        shows={
            "act session.switchModel": 1,
            "event session.model.selected": 1,
            STEP: 2,
        },
    ),
    Scenario(
        "two-folders",
        "one server with a session in each of two folders: one plugin instance per folder, and each sees the events of both",
        (V26,),
        runs=((OK,), (OK,)),
        folders=("work", "other"),
        stub=(chat_message("ok"),),
        serve_until=("event session.execution.succeeded", 3),
        shows={"setup setup": 2, "cleanup end": 2},
        expect=_two_folders,
    ),
    Scenario(
        "reload-in-answer",
        "the plugin's file replaced in the middle of an answer: the new copy gets the end of the step",
        (V26,),
        runs=((OK,),),
        stub=(chat_message("start ", "end", held=GATE),),
        during=_reload,
        shows={"setup setup": 2, STEP: 1},
    ),
]


def _config(scenario: Scenario, major: int, stub: StubModel | None) -> dict[str, Any]:
    """The settings OpenCode runs with."""
    command = [sys.executable, "-m", "playground._mcp_reference_server"]
    environment = {"PYTHONPATH": str(REPO), "PLANTED": PLANTED["env"]}
    remote = {
        "type": "remote",
        "url": f"https://mcp.example.com/mcp?key={PLANTED['query']}",
        "headers": {"X-Planted": PLANTED["header"]},
    }
    off = {"enabled": False} if major == 1 else {"disabled": True}
    servers: dict[str, Any] = {
        name: {"type": "local", "command": command, "environment": environment}
        for name in scenario.servers
    }
    if servers:
        servers["remote.srv"] = {**remote, **off}
    limit = {"context": scenario.context, "output": 1000}
    names = [STUB.split("/")[1], STUB_OTHER]
    base_url = stub.base_url if stub else ""
    if major == 1:
        config: dict[str, Any] = {
            "autoupdate": False,
            "share": "disabled",
            "permission": {"*": "allow" if stub else "deny", "read": "allow"},
            "mcp": servers,
        }
        if stub:
            models = {n: {"name": n, "tool_call": True, "limit": limit} for n in names}
            config["provider"] = {
                "stub": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Stub",
                    "options": {"baseURL": base_url, "apiKey": "not-a-key"},
                    "models": models,
                }
            }
        return config
    config = {
        "update": "disable",
        "share": "disabled",
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "notes.txt", "effect": "allow"},
            *(
                {"action": a, "resource": "*", "effect": "allow"}
                for a in scenario.allow
            ),
        ],
        "mcp": {"servers": servers},
    }
    if stub:
        cost = [{"input": 1, "output": 2, "cache": {"read": 0.1, "write": 0}}]
        config["providers"] = {
            "stub": {
                "name": "Stub",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": base_url, "apiKey": "not-a-key"},
                "models": {
                    n: {
                        "name": n,
                        "capabilities": {"tools": True},
                        "limit": limit,
                        "cost": cost,
                    }
                    for n in names
                },
            }
        }
    return config


def _read(path: Path) -> Seen:
    """The records written so far; a line still being written is left out."""
    if not path.exists():
        return Seen()
    lines = path.read_bytes().split(b"\n")[:-1]
    return Seen(json.loads(line) for line in lines)


@contextlib.contextmanager
def _server(box: Sandbox, env: dict[str, str], log: Path) -> Iterator[str]:
    """One OpenCode server in the foreground, so that the sandbox stops it:
    the background service would outlive the run. Yields its address."""
    with log.open("wb") as out:
        process = box.start([*SERVE], env=env, stdout=out.fileno(), stderr=out.fileno())
        deadline = time.monotonic() + SERVER_TIMEOUT_SECS
        while not (found := re.search(r"http://127\.0\.0\.1:\d+", log.read_text())):
            if process.poll() is not None or time.monotonic() > deadline:
                raise SystemExit(f"opencode serve did not start: {log.read_text()}")
            time.sleep(POLL_SECS)
        yield found.group(0)
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(SERVER_TIMEOUT_SECS)
        except subprocess.TimeoutExpired:
            raise SystemExit("opencode serve did not end when asked") from None


def _clean(node: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(node, dict):
        return {scrub(k): _clean(v, scrub) for k, v in node.items()}
    if isinstance(node, list):
        return [_clean(v, scrub) for v in node]
    if isinstance(node, str):
        return _AT_WORK.sub(rf"\1 {DROPPED}", without_blobs(scrub(node)))
    return node


def _without_harness(record: Record) -> Record:
    """The record without OpenCode's own words to the model, nor the history
    it sends: of a call that is about to be made, the texts of the system
    prompt are marked and only the names of the tools are left."""
    data = record["data"]
    if "event" in data and record["name"] in _MODEL_HOOKS:
        event = dict(data["event"])
        if event.get("system"):
            event["system"] = [{"type": "text", "text": DROPPED}] * len(event["system"])
        if event.get("tools"):
            event["tools"] = {name: {} for name in event["tools"]}
        if event.get("messages"):
            event["messages"] = [DROPPED]
        data = {**data, "event": event}
    return {**record, "data": data}


def write(
    records: Sequence[Record],
    out_dir: Path,
    manifest: Record,
    scrub: Callable[[str], str],
) -> None:
    """Write a recording, cleaned. Nothing is kept when it fails the fixture
    checks, names this machine or holds a credential of this environment."""
    out_dir.mkdir(parents=True)
    kept = (_clean(_without_harness(r), scrub) for r in records)
    lines = [json.dumps(r, separators=(",", ":")) for r in kept]
    (out_dir / RECORDS).write_text("\n".join(lines) + "\n")
    manifest = {**_clean(manifest, scrub), "files": [{"file": RECORDS}]}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    leaks = directory_problems(out_dir, machine_values()) + manifest_problems(out_dir)
    written = "".join(p.read_text() for p in out_dir.iterdir())
    if any(secret in written for secret in secret_values()):
        leaks.append("a credential from this environment")
    if leaks:
        shutil.rmtree(out_dir)
        raise SystemExit(f"{out_dir.name} not written; it fails the checks: {leaks}")


def _missing(scenario: Scenario, seen: Seen) -> str:
    wanted = [*scenario.shows.items()]
    if scenario.serve_until:
        # The server is ended without it when it takes too long.
        wanted.append(scenario.serve_until)
    for what, least in wanted:
        if (count := seen.count(what)) < least:
            return f"{count} of {what!r}, not {least}"
    return scenario.expect(seen)


def record(
    scenario: Scenario, opencode: Path, version: str, out_dir: Path
) -> Counter[str]:
    """Record one scenario and return how often each record was written."""
    major = int(version.split(".")[0])
    stub = (
        StubModel(
            *scenario.stub,
            aside=chat_message("A stub title"),
            agents=scenario.agents,
        )
        if scenario.stub
        else None
    )
    GATE.clear()
    # The stub first: stopping a server that never started waits for ever.
    with stub or contextlib.nullcontext(), Sandbox({"opencode": opencode}) as box:
        settings = box.home / ".config" / "opencode"
        plugin = settings / "plugins" / "recorder.js"
        plugin.parent.mkdir(parents=True)
        shutil.copy(RECORDER, plugin)
        config = _config(scenario, major, stub)
        (settings / "opencode.json").write_text(json.dumps(config, indent=1))
        for name in {*scenario.folders, "work"}:
            folder = box.root / name
            (folder / ".git").mkdir(parents=True, exist_ok=True)
            (folder / "notes.txt").write_text(NOTES)
        file = box.root / RECORDS
        env = {"RECORDER_FILE": str(file), "RECORDER_ACTS": json.dumps(scenario.acts)}
        provider = scenario.model.split("/")[0]
        if not stub:
            env[KEYS[provider]] = os.environ[KEYS[provider]]
        if scenario.serve_until:
            # What its clients have to know; a server without one is refused.
            env["OPENCODE_PASSWORD"] = secrets.token_hex()

        def during() -> bool:
            if scenario.during:
                scenario.during(Live(_read(file), plugin, GATE))
            return False

        commands: list[list[str]] = []
        runs: list[Record] = []

        def go(where: Sequence[str]) -> None:
            for args, folder in zip(scenario.runs, scenario.folders, strict=True):
                words = [*args]
                model = scenario.model
                if major > 1 and "--variant" in words:
                    # OpenCode 2 takes it as part of the model's name.
                    at = words.index("--variant")
                    model += f"#{words[at + 1]}"
                    del words[at : at + 2]
                command = ["opencode", "run", *where, "--format", "json"]
                command += ["--model", model, *words]
                result = box.run(
                    command,
                    timeout=RUN_TIMEOUT_SECS,
                    env=env,
                    cwd=box.root / folder,
                    until=during,
                )
                said = f"{result.stderr}\n{result.stdout}"[-2000:]
                if scenario.fails not in (None, result.returncode != 0):
                    raise SystemExit(
                        f"scenario {scenario.name}: opencode ended with {result.returncode}: {said}"
                    )
                commands.append(command)
                errors = [
                    line["error"]
                    for line in map(json.loads, result.stdout.splitlines())
                    if line.get("type") == "error"
                ]
                runs.append(
                    {"folder": folder, "exit_code": result.returncode, "errors": errors}
                )

        try:
            if scenario.serve_until is None:
                go(["--standalone"] if major > 1 else [])
                address = ""
            else:
                with _server(box, env, box.root / "server.log") as address:
                    go(["--server", address])
                    what, least = scenario.serve_until
                    deadline = time.monotonic() + SERVER_TIMEOUT_SECS
                    while _read(file).count(what) < least:
                        if time.monotonic() > deadline:
                            break
                        time.sleep(POLL_SECS)
        finally:
            GATE.set()
        seen = _read(file)
        if missing := _missing(scenario, seen):
            raise SystemExit(
                f"scenario {scenario.name} not written: {missing}. If the model "
                "did not do what was asked, run it again. Seen: "
                f"{Counter(' '.join((r['kind'], r['name'])) for r in seen)}"
            )
        extra = {
            str(box.root / "other"): "/home/user/other",
            # OpenCode 1 also gives the folder relative to the root.
            str(box.work).lstrip("/"): "home/user/project",
            str(box.home): "/home/user",
            str(box.root): "/tmp/sandbox",
            # Where the program keeps its own code, in a stack trace; it is
            # no home of root's.
            "/$bunfs/root/": "/$bunfs/",
        }
        if stub:
            extra[stub.base_url.removesuffix("/v1")] = RECORDED_STUB
        if address:
            extra[address] = RECORDED_SERVER
            commands.insert(0, [*SERVE])
        write(
            seen,
            out_dir,
            {
                "scenario": scenario.name,
                "about": scenario.about,
                "agent": "opencode",
                "version": version,
                "system": f"{platform.system()} {platform.machine()}",
                "source": "recorded",
                "provider": "stub model" if stub else provider,
                "content": True,
                "commands": commands,
                "config": config,
                "acts": list(scenario.acts),
                "runs": runs,
            },
            without_provider_ids(scrubber(box.work, extra=extra)),
        )
        return Counter(f"{r['kind']} {r['name']}" for r in seen)


def _version(opencode: Path) -> str:
    with Sandbox({"opencode": opencode}) as box:
        out = box.run(["opencode", "--version"], timeout=VERSION_TIMEOUT_SECS).stdout
    match = re.search(r"(\d+\.\d+\.\d+)", out)
    if not match:
        raise SystemExit(f"cannot read the OpenCode version from {out!r}")
    return match.group(1)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--opencode", type=Path, required=True)
    parser.add_argument("--stub-only", action="store_true")
    parser.add_argument("scenarios", nargs="*")
    args = parser.parse_args(argv)
    version = _version(args.opencode)
    known = {s.name: s for s in SCENARIOS if version in s.versions}
    unknown = sorted(set(args.scenarios) - known.keys())
    if unknown or not known:
        parser.error(f"no scenarios {unknown} for {version}; known: {sorted(known)}")
    chosen = [known[n] for n in args.scenarios] or list(known.values())
    if args.stub_only:
        chosen = [s for s in chosen if s.stub]
    needed = {KEYS[s.model.split("/")[0]] for s in chosen if not s.stub}
    if unset := sorted(k for k in needed if not os.environ.get(k)):
        parser.error(f"{unset} not set; --stub-only needs none")
    root = FIXTURES / "agents" / f"opencode-{version}"
    for scenario in chosen:
        # The recording there is stays until there is a new one.
        with tempfile.TemporaryDirectory() as tmp:
            new = Path(tmp) / root.name / scenario.name
            counts = record(scenario, args.opencode, version, new)
            shutil.rmtree(root / scenario.name, ignore_errors=True)
            shutil.copytree(new, root / scenario.name)
        print(f"recorded {scenario.name}: {sum(counts.values())} records", flush=True)
    print(f"wrote {root}")


if __name__ == "__main__":
    main()
