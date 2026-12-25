"""Record the Codex CLI's OTLP export, and what its hooks read, as fixtures.

    python tests/otlp/record_codex.py --codex <program> [scenario ...]

``--codex`` is the program of the version to record, installed into a
folder of its own:

    npm install --prefix ~/.cache/fd-codex --ignore-scripts @openai/codex@<version>
    # then --codex ~/.cache/fd-codex/node_modules/.bin/codex

Each scenario runs the real Codex in the agent sandbox
(tests/agents/sandbox.py) with a throwaway home, its telemetry pointed at
a local recorder and at nothing else, and writes the requests, scrubbed,
to ``tests/fixtures/otlp/codex-<version>/<scenario>/``. Naming scenarios
records only those; naming none records all, and replaces the version's
directory.

The scenarios marked "OpenAI" in ``SCENARIOS`` make a few short model
calls with ``OPENAI_API_KEY``, which only the one Codex process gets, in
``CODEX_API_KEY``. The others run against tests/agents/stub_model.py and
need no key (``--stub-only`` records just those). Run it by hand, never in
CI.

A scenario states what its recording must show and is not written when the
run did not show it. A model does not always do as asked: run it again.

Needs ``opentelemetry-proto``, and ``mcp`` for the MCP scenario: the
environment of the sensor's dev dependencies has both.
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
from agents.sandbox import Sandbox  # noqa: E402
from agents.stub_model import (  # noqa: E402
    Reply,
    StubModel,
    failed,
    http_error,
    message,
)
from fixture_checks import FIXTURES  # noqa: E402
from recorder import (  # noqa: E402
    ATTRIBUTES_HEADER,
    REPO,
    SIGNALS,
    Recorder,
    json_value,
    scrubber,
    without_provider_ids,
    write_scenario,
)

# The cheapest model that shows every behaviour recorded here.
MODEL = "gpt-5.6-luna"
# A run is a few short model turns; this bounds a stuck one.
RUN_TIMEOUT_SECS = 180.0
# `codex --version` answers at once; this allows for a loaded machine.
VERSION_TIMEOUT_SECS = 30.0
# Codex exports every second and once more at its end.
QUIET_SECS = 2.5
QUIET_DEADLINE_SECS = 15.0
# How many model requests show that a hook makes Codex go on for ever.
ENDLESS_REQUESTS = 5
HOOK_TIMEOUT_SECS = 5
# A `codex exec` that fails ends without sending what it logged in its last
# second, which is the failure itself. Its SessionEnd hook, which Codex
# waits for (at most 3 seconds), is held for longer than one export
# interval, so that the recording has it.
FAILED_END_WAIT_SECS = 1.5
# What the recorded exporter address is replaced by: OTLP/HTTP's own port.
RECORDED_ENDPOINT = "http://127.0.0.1:4318"
RECORDED_STUB = "http://127.0.0.1:8080"

HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "SubagentStart",
    "SubagentStop",
    "PostCompact",
    "Stop",
    "SessionEnd",
)
# What a `flightdeck` that does not know `agent-hook` does: usage on
# stderr, exit status 2, which Codex reads as a refusal.
OLD_FLIGHTDECK = """#!/bin/sh
cat >/dev/null
echo "flightdeck: unknown command \\"agent-hook\\"" >&2
echo "Usage: flightdeck [command] [flags]" >&2
exit 2
"""
DENY_SECOND_ECHO = {
    "event": "PreToolUse",
    "contains": '"text":"two"',
    "answer": {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Flightdeck: refused for the recording",
        }
    },
}

Record = dict[str, Any]


@dataclass
class Seen:
    """What a scenario produced, before scrubbing."""

    records: list[Record]
    hooks: list[Record]
    runs: list[Record]

    def named(self, name: str) -> list[Record]:
        return [r for r in self.records if r.get("event.name") == name]

    def calls(self) -> list[Record]:
        """The records that carry a finished call's token counts."""
        return [r for r in self.named("codex.sse_event") if "input_token_count" in r]


@dataclass(frozen=True)
class Run:
    """One Codex process. ``args`` come after ``codex exec``; RESUME in
    them stands for the id of the first run's session."""

    args: tuple[str, ...]
    fails: bool = False
    # A hook command that replaces the recorder for one event.
    hook: tuple[str, str] | None = None
    # Stop after this many model requests of the stub.
    stop_after: int = 0


@dataclass(frozen=True)
class Scenario:
    name: str
    about: str
    runs: tuple[Run, ...]
    protocol: str = "json"
    content: bool = True
    # The stub's answers; none means OpenAI.
    stub: tuple[Reply, ...] = ()
    websockets: bool = False
    mcp: bool = False
    key: str = ""
    answers: tuple[dict[str, Any], ...] = ()
    config: str = ""
    expect: Callable[[Seen], str] = field(default=lambda seen: "")


RESUME = "<session>"
OK = "Reply with the single word ok"
READ = "Run `cat three.txt` with your shell tool, then reply with only the second line of its output."


def _bash(seen: Seen) -> str:
    if not any(
        r.get("tool_name") == "exec_command" for r in seen.named("codex.tool_result")
    ):
        return "no exec_command ran"
    return "" if seen.calls() else "no call with token counts"


def _subagent(seen: Seen) -> str:
    starts = [h for h in seen.hooks if h["event"] == "SubagentStart"]
    stops = [h for h in seen.hooks if h["event"] == "SubagentStop"]
    sessions = {r["conversation.id"] for r in seen.calls()}
    if len(starts) != 1 or len(stops) != 1 or len(sessions) != 2:
        return f"{len(starts)} sub-agent starts, {len(stops)} stops, {len(sessions)} sessions with calls, not 1, 1 and 2"
    return ""


def _mcp(seen: Seen) -> str:
    asked = [
        h
        for h in seen.hooks
        if h["event"] == "PreToolUse" and b'"tool_name":"mcp__' in h["body"]
    ]
    ran = [r for r in seen.named("codex.tool_result") if r.get("mcp_server")]
    if len(asked) != 3 or len(ran) != 2:
        return f"{len(asked)} MCP calls asked about and {len(ran)} run, not 3 and 2"
    return ""


def _resumed(seen: Seen) -> str:
    sessions = {r["conversation.id"] for r in seen.calls()}
    prompts = len(seen.named("codex.user_prompt"))
    if len(sessions) != 1 or prompts != 2:
        return f"{len(sessions)} sessions and {prompts} prompts, not 1 and 2"
    return ""


def _refused(status: str) -> Callable[[Seen], str]:
    def check(seen: Seen) -> str:
        found = {
            str(r.get("http.response.status_code"))
            for r in seen.records
            if r.get("endpoint") == "/responses" or "error.message" in r
        }
        return "" if status in found else f"no refusal with status {status}: {found}"

    return check


def _model_refused(seen: Seen) -> str:
    # Over its WebSocket Codex is told in the stream, so no record has an
    # HTTP status.
    said = [str(r.get("error.message")) for r in seen.named("codex.sse_event")]
    return "" if any("does not exist" in s for s in said) else f"no refusal: {said}"


def _stream(seen: Seen) -> str:
    done = [
        r
        for r in seen.named("codex.sse_event")
        if r.get("event.kind") == "response.completed"
    ]
    if len(done) != 2 or len(seen.calls()) != 1:
        return f"{len(done)} completed records and {len(seen.calls())} with token counts, not 2 and 1"
    return ""


def _stream_failed(seen: Seen) -> str:
    kinds = {r.get("event.kind") for r in seen.named("codex.sse_event")}
    if "response.failed" not in kinds:
        return f"no response.failed record: {kinds}"
    return ""


def _upgrade_refused(seen: Seen) -> str:
    refused = [
        r
        for r in seen.named("codex.websocket_connect")
        if str(r.get("http.response.status_code")) == "426"
    ]
    return "" if refused and seen.calls() else "no 426 followed by a call"


def _exit_two(seen: Seen) -> str:
    got = [r["model_requests"] for r in seen.runs]
    if got[:2] != [0, 1] or got[2] < ENDLESS_REQUESTS or got[3] != 1:
        return f"model requests {got}, not 0, 1, {ENDLESS_REQUESTS} or more, 1"
    return ""


SCENARIOS = [
    # OpenAI.
    Scenario(
        "bash-no-content-protobuf",
        "a shell command, over the binary protocol, with every content switch off",
        (Run((READ,)),),
        protocol="binary",
        content=False,
        expect=_bash,
    ),
    Scenario(
        "bash-content-json",
        "the same with prompts and answers logged, over JSON",
        (Run((READ,)),),
        expect=_bash,
    ),
    Scenario(
        "subagent-content-protobuf",
        "a session that starts one sub-agent and waits for it",
        (
            Run(
                (
                    "--subagents",
                    "Spawn exactly one sub-agent whose whole task is: reply with the single word ok. Wait for it, then reply with the single word done.",
                )
            ),
        ),
        protocol="binary",
        expect=_subagent,
    ),
    Scenario(
        "mcp-json",
        "three calls of an MCP tool, the second refused by a PreToolUse hook",
        (
            Run(
                (
                    "Call the echo tool of the reference MCP server three times, one after another, with text 'one', then 'two', then 'three', even if a call is refused. Then reply with the single word ok.",
                )
            ),
        ),
        mcp=True,
        answers=(DENY_SECOND_ECHO,),
        expect=_mcp,
    ),
    Scenario(
        "resume-json",
        "a session that ends and is resumed by a second process",
        (Run((OK,)), Run(("resume", RESUME, OK))),
        expect=_resumed,
    ),
    Scenario(
        "model-error-json",
        "a model the provider does not have",
        (Run(("-m", "gpt-no-such-model", OK), fails=True),),
        expect=_model_refused,
    ),
    Scenario(
        "auth-error-json",
        "a key the provider refuses",
        (Run((OK,), fails=True),),
        key="invalid-key-for-the-recording",
        expect=_refused("401"),
    ),
    # The stub model.
    Scenario(
        "http-stream-json",
        "one call over plain HTTP streaming: its end is logged twice, once with token counts",
        (Run((OK,)),),
        stub=(message("ok"),),
        expect=_stream,
    ),
    Scenario(
        "stream-failed-json",
        "a stream that reports response.failed, on every attempt",
        (Run((OK,), fails=True),),
        stub=(failed("stub failed text"),),
        expect=_stream_failed,
    ),
    Scenario(
        "http-500-json",
        "a provider that answers HTTP 500, on every attempt",
        (Run((OK,), fails=True),),
        stub=(http_error(500, "stub error text"),),
        expect=_refused("500"),
    ),
    Scenario(
        "websocket-426-json",
        "a provider that refuses the WebSocket upgrade, so that Codex goes on over HTTP and the run succeeds",
        (Run((OK,)),),
        stub=(message("ok"),),
        websockets=True,
        expect=_upgrade_refused,
    ),
    Scenario(
        "hook-exit-2-json",
        "a hook program that prints usage on stderr and exits 2, as a flightdeck without agent-hook does: "
        "it blocks the prompt, and as a Stop hook it makes Codex call the model until it is stopped; "
        "each is followed by the same command guarded with 2>/dev/null || exit 0, which changes nothing",
        (
            Run((OK,), hook=("UserPromptSubmit", "{old}")),
            Run((OK,), hook=("UserPromptSubmit", "{old} 2>/dev/null || exit 0")),
            Run((OK,), hook=("Stop", "{old}"), stop_after=ENDLESS_REQUESTS, fails=True),
            Run((OK,), hook=("Stop", "{old} 2>/dev/null || exit 0")),
        ),
        stub=(message("ok"),),
        expect=_exit_two,
    ),
]


def _config(
    scenario: Scenario,
    run: Run,
    endpoint: str,
    stub: StubModel | None,
    hooks: Path,
    old: Path,
) -> str:
    """The settings Codex runs with, after the sandbox's own."""
    content = json.dumps(scenario.content)
    attributes = ",".join(
        [
            f"flightdeck.capture_prompts={content}",
            "flightdeck.user=user",
            "host.name=host",
        ]
    )
    lines = [
        f'model = "{"stub-model" if stub else MODEL}"',
        'approval_policy = "never"',
        'sandbox_mode = "read-only"',
    ]
    if stub:
        lines.append('model_provider = "stub"')
    else:
        lines.append('model_reasoning_effort = "low"')
    lines += [
        "",
        "[otel]",
        f"log_user_prompt = {content}",
        f"log_agent_responses = {content}",
        "log_sse_deltas = false",
        "",
        "[otel.exporter.otlp-http]",
        f'endpoint = "{endpoint}/v1/logs"',
        f'protocol = "{scenario.protocol}"',
        "",
        "[otel.exporter.otlp-http.headers]",
        'Authorization = "Bearer tok_dev"',
        f'{ATTRIBUTES_HEADER} = "{attributes}"',
    ]
    if stub:
        lines += [
            "",
            "[model_providers.stub]",
            'name = "stub"',
            f'base_url = "{stub.base_url}"',
            'wire_api = "responses"',
            f"supports_websockets = {json.dumps(scenario.websockets)}",
        ]
    if scenario.mcp:
        lines += [
            "",
            "[mcp_servers.reference]",
            f"command = {json.dumps(sys.executable)}",
            'args = ["-m", "playground._mcp_reference_server"]',
            f"env = {{ PYTHONPATH = {json.dumps(str(REPO))} }}",
            'default_tools_approval_mode = "approve"',
        ]
    recorder = f"/usr/bin/python3 '{REPO / 'tests/agents/record_hook.py'}' '{hooks}'"
    for event in HOOK_EVENTS:
        command = recorder
        if run.hook and run.hook[0] == event:
            command = run.hook[1].format(old=f"'{old}'")
        elif run.fails and event == "SessionEnd":
            command = f"{recorder} {FAILED_END_WAIT_SECS}"
        lines += [
            "",
            f"[[hooks.{event}]]",
            f"[[hooks.{event}.hooks]]",
            'type = "command"',
            f"command = {json.dumps(command)}",
            f"timeout = {HOOK_TIMEOUT_SECS}",
        ]
    return "\n".join(lines) + "\n"


def _records(requests: Sequence[Record]) -> list[Record]:
    """The attributes of every recorded log record, by time."""
    found: list[tuple[int, Record]] = []
    for request in requests:
        if request["content_type"] == "application/json":
            for resource in json.loads(request["body"]).get("resourceLogs", []):
                for scope in resource.get("scopeLogs", []):
                    for r in scope.get("logRecords", []):
                        attrs = {
                            a["key"]: json_value(a.get("value"))
                            for a in r.get("attributes", [])
                        }
                        found.append((int(r.get("observedTimeUnixNano") or 0), attrs))
            continue
        export = SIGNALS[request["path"]][1].FromString(request["body"])
        for resource in export.resource_logs:
            for scope in resource.scope_logs:
                for r in scope.log_records:
                    attrs = {
                        a.key: getattr(a.value, a.value.WhichOneof("value") or "", None)
                        for a in r.attributes
                    }
                    found.append((r.observed_time_unix_nano, attrs))
    return [attrs for _, attrs in sorted(found, key=lambda f: f[0])]


def _outcome(stdout: str) -> Record:
    """What Codex itself said about a run (``--json``): the session and,
    when the turn finished, its token counts."""
    out: Record = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            out["session"] = event["thread_id"]
        elif event.get("type") == "turn.completed":
            out["usage"] = event["usage"]
    return out


def record(
    scenario: Scenario, codex: Path, version: str, out_dir: Path
) -> Counter[str]:
    """Record one scenario and return how often each record was sent."""
    receiver = Recorder()
    receiver.start()
    stub = StubModel(*scenario.stub) if scenario.stub else None
    try:
        # The stub first: stopping a server that never started waits for ever.
        with stub or contextlib.nullcontext(), Sandbox({"codex": codex}) as box:
            (box.work / "three.txt").write_text("first line\nsecond line\nthird line\n")
            hooks = box.root / "hooks"
            hooks.mkdir()
            (hooks / ANSWERS).write_text(json.dumps(scenario.answers))
            old = box.root / "old-flightdeck"
            old.write_text(OLD_FLIGHTDECK)
            old.chmod(0o755)
            key = {}
            if not stub:
                key["CODEX_API_KEY"] = scenario.key or os.environ["OPENAI_API_KEY"]
            runs: list[Record] = []
            commands: list[list[str]] = []
            configs: list[str] = []
            for run in scenario.runs:
                text = _config(scenario, run, receiver.endpoint, stub, hooks, old)
                box.write_config("codex", text)
                if text not in configs:
                    configs.append(text)
                command = [
                    "codex",
                    "exec",
                    "--skip-git-repo-check",
                    "--json",
                    "--dangerously-bypass-hook-trust",
                    *(runs[0]["session"] if a == RESUME else a for a in run.args),
                ]
                before = len(stub.model_requests) if stub else 0

                def endless(limit: int = run.stop_after, start: int = before) -> bool:
                    return (
                        stub is not None and len(stub.model_requests) - start >= limit
                    )

                result = box.run(
                    command,
                    timeout=RUN_TIMEOUT_SECS,
                    env=key,
                    until=endless if run.stop_after else None,
                )
                if (result.returncode != 0) != run.fails:
                    raise SystemExit(
                        f"scenario {scenario.name}: codex ended with {result.returncode}: "
                        f"{(result.stderr or result.stdout)[-2000:]}"
                    )
                receiver.wait_quiet(QUIET_SECS, QUIET_DEADLINE_SECS)
                outcome = _outcome(result.stdout)
                outcome["exit_code"] = result.returncode
                if stub:
                    outcome["model_requests"] = len(stub.model_requests) - before
                if result.stopped:
                    outcome["stopped_by_the_recorder"] = True
                if run.fails:
                    outcome["session_end_hook_held_secs"] = FAILED_END_WAIT_SECS
                if run.hook:
                    outcome["hook"] = {
                        "event": run.hook[0],
                        "command": run.hook[1].format(old="flightdeck agent-hook"),
                    }
                runs.append(outcome)
                commands.append(command)
            requests = list(receiver.requests)
            read = read_hooks(hooks)
            missing = scenario.expect(Seen(_records(requests), read, runs))
            if missing:
                raise SystemExit(
                    f"scenario {scenario.name} not written: {missing}. If the model "
                    "did not do what was asked, run it again"
                )
            extra = {
                str(box.home): "/home/user",
                str(box.bin): "/usr/local/bin",
                str(box.root): "/tmp/sandbox",
                str(codex.resolve().parents[1]): "/usr/local/lib/codex",
                receiver.endpoint: RECORDED_ENDPOINT,
            }
            if stub:
                extra[stub.base_url.removesuffix("/v1")] = RECORDED_STUB
            scrub = without_provider_ids(scrubber(box.work, extra=extra))
            write_scenario(
                requests,
                out_dir,
                {
                    "scenario": scenario.name,
                    "about": scenario.about,
                    "agent": "codex",
                    "version": version,
                    "system": f"{platform.system()} {platform.machine()}",
                    "source": "recorded",
                    "provider": "stub model" if stub else "OpenAI",
                    "content": scenario.content,
                    "commands": [[scrub(a) for a in c] for c in commands],
                    "config": [scrub(c) for c in configs],
                    "runs": runs,
                },
                scrub,
                hooks=read,
            )
            return Counter(str(r.get("event.name")) for r in _records(requests))
    finally:
        receiver.shutdown()


def _version(codex: Path) -> str:
    with Sandbox({"codex": codex}) as box:
        out = box.run(["codex", "--version"], timeout=VERSION_TIMEOUT_SECS).stdout
    match = re.search(r"(\d+\.\d+\.\d+)", out)
    if not match:
        raise SystemExit(f"cannot read the Codex version from {out!r}")
    return match.group(1)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--codex", type=Path, required=True)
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
    if any(not s.stub and not s.key for s in chosen) and not os.environ.get(
        "OPENAI_API_KEY"
    ):
        parser.error("OPENAI_API_KEY is not set; --stub-only needs none")
    version = _version(args.codex)
    root = FIXTURES / "otlp" / f"codex-{version}"
    if not args.scenarios and not args.stub_only:
        shutil.rmtree(root, ignore_errors=True)
    for scenario in chosen:
        shutil.rmtree(root / scenario.name, ignore_errors=True)
        counts = record(scenario, args.codex, version, root / scenario.name)
        print(f"recorded {scenario.name}: {dict(counts)}", flush=True)
    print(f"wrote {root}")


if __name__ == "__main__":
    main()
