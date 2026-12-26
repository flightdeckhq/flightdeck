"""Record Claude Code's OTLP export as test fixtures.

    python tests/otlp/record_claude_code.py --claude <program> [scenario ...]

Runs a few ``claude -p`` scenarios with Claude Code's telemetry pointed
at a local OTLP/HTTP recorder, then writes each request, filtered and
scrubbed, to ``tests/fixtures/otlp/claude-code-<version>/<scenario>/``
with a ``manifest.json`` naming the files in the order they arrived.

``--claude`` (or ``FD_RECORD_CLAUDE``) is the program of the version to
record, in a folder of its own:

    mkdir -p ~/.cache/fd-claude && cd ~/.cache/fd-claude
    npm pack @anthropic-ai/claude-code-linux-x64@<version>
    tar xzf anthropic-ai-claude-code-linux-x64-<version>.tgz
    # then --claude ~/.cache/fd-claude/package/claude

Your own Claude Code is never run: every ``claude`` on PATH, and anything
in ``~/.local/share/claude``, ``~/.local/bin`` or ``~/.claude``, is
refused. An npm install that is not on PATH is not recognised. Each
scenario gets a home, a configuration folder and an environment of its
own, made for it and deleted afterwards, so no login, setting, plugin or
memory file of yours is in a recording.

Each scenario makes real model calls with ``ANTHROPIC_API_KEY`` (a
throwaway home has no login), so run it by hand when Claude Code changes,
never in CI. Naming scenarios records only those, replacing their
directories; naming none records all and replaces the version's, except
one edited by hand (its manifest says so).

Needs a Python with ``opentelemetry-proto`` and, for the MCP scenarios,
the ``mcp`` package: the environment of the sensor's dev dependencies has
both.

A scenario states what its recording must show, and is not written when
the run did not show it. The model does not always do as asked: run it
again. Failures of the API come from anthropic_fault_proxy.py.

What reaches a fixture (recorder.py does the cleaning):
- Log records Flightdeck never maps and that describe the recording
  machine (managed settings, bundled plugins, the user's claude.ai
  connector connections) are dropped.
- Identity attributes (``user.email``, ``user.account_uuid``,
  ``user.account_id``, ``user.id``, ``organization.id``, ``host.name``,
  ``host.id``) are replaced by fixed placeholders, and machine paths by
  ``/home/user`` stand-ins.
- What the model said and what Claude Code told it are placeholders with
  their length; prompts and the commands they ask for stay.
- JSON requests stay JSON; protobuf requests are stored uncompressed,
  with the encoding they were sent in recorded in the manifest.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The checker owns the placeholders, so what the recorder writes and what
# the test accepts cannot drift apart; both modules sit next to this one.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from anthropic_fault_proxy import CUT, HOLD, Fault, FaultProxy, overload  # noqa: E402
from fixture_checks import DROPPED_EVENTS  # noqa: E402
from recorded_words import CLAUDE_CODE, reducer_of  # noqa: E402
from recorder import (  # noqa: E402
    REPO,
    Recorder,
    dashed,
    log_records,
    scrubber,
    write_scenario,
)

FIXTURES = REPO / "tests" / "fixtures" / "otlp"
# The cheapest current model.
MODEL = "claude-haiku-5-5"
# The cheapest model without effort levels: what a record looks like when
# Claude Code sends none.
MODEL_WITHOUT_EFFORT = "claude-haiku-4-5"
# A scenario is a few model turns; this bounds a stuck one.
SCENARIO_TIMEOUT_SECS = 240.0
# `claude --version` answers at once; this allows for a loaded machine.
VERSION_TIMEOUT_SECS = 60.0
# How often a running scenario is looked at. Short beside any model call.
POLL_SECS = 0.05
# The exporters flush every second (see BASE_ENV) and once more at exit;
# a recording is complete once no request has arrived for this long.
QUIET_SECS = 4.0
QUIET_DEADLINE_SECS = 30.0
# What the recorder's and the proxy's addresses are replaced by: OTLP/HTTP's
# own port, and a port no recording uses otherwise.
RECORDED_ENDPOINT = "http://127.0.0.1:4318"
RECORDED_PROXY = "http://127.0.0.1:8080"

BASE_ENV = {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_METRICS_EXPORTER": "otlp",
    "OTEL_TRACES_EXPORTER": "otlp",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
    "OTEL_LOGS_EXPORT_INTERVAL": "1000",
    "OTEL_METRIC_EXPORT_INTERVAL": "1000",
    "OTEL_TRACES_EXPORT_INTERVAL": "1000",
}
TOOL_DETAILS = {"OTEL_LOG_TOOL_DETAILS": "1"}
JSON = {"OTEL_EXPORTER_OTLP_PROTOCOL": "http/json", **TOOL_DETAILS}
JSON_PROMPTS = {**JSON, "OTEL_LOG_USER_PROMPTS": "1"}

PYTHON = os.environ.get("FD_RECORD_PYTHON", sys.executable)
MCP_SERVER = "flightdeck-mcp-reference"
MCP_ECHO = f"mcp__{MCP_SERVER}__echo"
# A word no request of Claude Code's own holds: how the fault proxy knows
# the prompt's requests, and what an unlogged tool input is looked for by.
MARKER = "quibblefrost"

Record = dict[str, Any]


@dataclass
class Seen:
    """What a scenario sent, before scrubbing."""

    # The log records' attributes, in the order Claude Code emitted them.
    records: list[Record]
    resource_keys: set[str]

    def named(self, name: str) -> list[Record]:
        return [r for r in self.records if r.get("event.name") == name]

    def main(self, name: str) -> list[Record]:
        """The records of the conversation itself, which ``claude -p``
        names ``sdk``."""
        return [r for r in self.named(name) if r.get("query_source") == "sdk"]


@dataclass(frozen=True)
class Scenario:
    name: str
    about: str
    prompt: str
    expect: Callable[[Seen], str]
    env: Mapping[str, str] = field(default_factory=lambda: JSON_PROMPTS)
    args: tuple[str, ...] = ()
    model: str = MODEL
    mcp: bool = False
    # What the proxy in front of the API does to the prompt's requests.
    fault: Fault | None = None
    # Interrupt Claude Code (SIGINT) once the proxy holds the reply.
    interrupt: bool = False
    may_fail: bool = False


# -- what a recording must show ------------------------------------------------


def _bash(seen: Seen) -> str:
    """One Bash call was refused, one failed and one succeeded."""
    refused = any(r.get("decision") == "reject" for r in seen.named("tool_decision"))
    ended = {
        str(r.get("success"))
        for r in seen.named("tool_result")
        if r.get("tool_name") == "Bash"
    }
    if refused and ended == {"true", "false"}:
        return ""
    return f"Bash calls ended {sorted(ended)}, refused: {refused}"


def _subagent(seen: Seen) -> str:
    if seen.named("subagent_completed") and any(
        r.get("agent_id") for r in seen.named("api_request")
    ):
        return ""
    return "no sub-agent made a call and completed"


def _subagent_resumed(seen: Seen) -> str:
    """A sub-agent completed, then ran and completed again under the same
    agent_id; the problem when the recording does not show that."""
    for agent in {r["agent_id"] for r in seen.records if r.get("agent_id")}:
        names = [
            r.get("event.name") for r in seen.records if r.get("agent_id") == agent
        ]
        if "subagent_completed" not in names:
            continue
        after = names[names.index("subagent_completed") + 1 :]
        if "api_request" in after and "subagent_completed" in after:
            return ""
    return "no sub-agent ran and completed again after its subagent_completed"


def _subagent_woken(seen: Seen) -> str:
    """The parent was told a sub-agent had stopped, sent it no message, and
    the sub-agent then ran again and completed once, at its end; the problem
    when the recording does not show that."""
    records = seen.records
    if any(r.get("tool_name") == "SendMessage" for r in records):
        return "the parent sent the sub-agent a message"
    agents = {r["agent_id"] for r in records if r.get("agent_id")}
    for i, r in enumerate(records):
        prompt = str(r.get("prompt") or "")
        if r.get("event.name") != "user_prompt" or "<task-notification>" not in prompt:
            continue
        for agent in agents:
            if f"<task-id>{agent}</task-id>" not in prompt:
                continue
            before, after = (
                [x.get("event.name") for x in part if x.get("agent_id") == agent]
                for part in (records[:i], records[i + 1 :])
            )
            if (
                "subagent_completed" not in before
                and "api_request" in after
                and "subagent_completed" in after
            ):
                return ""
    return "no sub-agent ran again after the parent was told it had stopped"


def _mcp(seen: Seen) -> str:
    if any(
        MCP_SERVER in str(r.get("tool_parameters")) for r in seen.named("tool_result")
    ):
        return ""
    return "no result of the MCP tool"


def _api_error(seen: Seen) -> str:
    return "" if seen.main("api_error") else "no api_error of the prompt's request"


def _effort(seen: Seen) -> str:
    sent = {str(r.get("effort")) for r in seen.main("api_request")}
    return "" if sent == {"high"} else f"effort {sorted(sent)}, not high"


def _answered(seen: Seen) -> str:
    if any("request_status" not in r for r in seen.main("api_request")):
        return ""
    return "no finished api_request after the refused ones"


def _broken(seen: Seen) -> str:
    sent = [str(r.get("request_status")) for r in seen.main("api_request")]
    if "failed" in sent and "None" in sent[sent.index("failed") :]:
        return ""
    return f"request_status {sent}, not failed and then none"


def _cancelled(seen: Seen) -> str:
    sent = [str(r.get("request_status")) for r in seen.main("api_request")]
    return "" if "cancelled" in sent else f"request_status {sent}, not cancelled"


def _tool_names(seen: Seen) -> str:
    """The MCP server and tool are named, the input is not sent, and the
    resource has the host's name."""
    results = [json.dumps(r) for r in seen.named("tool_result")]
    if not any(MCP_SERVER in r and "echo" in r for r in results):
        return "no tool_result names the MCP server and its tool"
    if any(MARKER in json.dumps(r) for r in seen.records):
        return "the tool's input was sent"
    if "host.name" not in seen.resource_keys:
        return "no host.name in the resource"
    return ""


def _auto(seen: Seen) -> str:
    """Auto mode judged a tool call."""
    if any("classifier_verdict" in r for r in seen.named("tool_decision")):
        return ""
    return "no tool_decision with a verdict of auto mode"


# The last is refused, because it reads outside the working directory.
BASH_PROMPT = "This is a test of error handling. Run three commands with the Bash tool, one call at a time, waiting for each result before the next: 1. `echo recorded` 2. `ls fd-otlp-missing` (it fails; go on) 3. `ls /fd-otlp-missing` (it is refused; go on). Make all three calls, whatever they return, and no other. Then reply with one word."
BASH_ARGS = ("--allowedTools", "Bash(ls:*)", "Bash(echo:*)")
# Long enough an answer to be interrupted in, and none of a tool's.
TEXT_PROMPT = f"The code word is {MARKER}. Without using any tool, write three sentences about rivers."

SCENARIOS = [
    Scenario(
        "bash-json-prompts",
        "Bash calls (one refused, one failing) over http/json with prompts and responses logged",
        BASH_PROMPT,
        _bash,
        args=BASH_ARGS,
    ),
    Scenario(
        "bash-protobuf-gzip",
        "the same calls over http/protobuf with gzip, prompts not logged, on a model without effort levels",
        BASH_PROMPT,
        _bash,
        env={
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_COMPRESSION": "gzip",
            **TOOL_DETAILS,
        },
        args=BASH_ARGS,
        model=MODEL_WITHOUT_EFFORT,
    ),
    Scenario(
        "subagent-json",
        "a general-purpose sub-agent that runs a Bash call",
        "Use the Agent tool to start a general-purpose sub-agent whose only job is to run `echo from-child` with the Bash tool and report the output. Then reply with one word.",
        _subagent,
        args=("--allowedTools", "Agent", "Bash(echo:*)"),
    ),
    Scenario(
        "subagent-resume-json",
        "a sub-agent that completes and is resumed with SendMessage",
        "Use the Agent tool to start a general-purpose sub-agent whose only job is to run `echo first-run` with the Bash tool and report the output. Wait until it has finished. Then use the SendMessage tool to send that same sub-agent (address it by the agent id the Agent tool returned) this message: Run `echo second-run` with the Bash tool and report the output. Wait until it has finished again, then reply with one word.",
        _subagent_resumed,
        args=("--allowedTools", "Agent", "SendMessage", "Bash(echo:*)"),
    ),
    # `claude -p` ends a few seconds after its last answer, whatever still
    # runs in the background, so the parent is given something to wait for.
    Scenario(
        "subagent-wake-json",
        "a sub-agent that stops with its background Bash task running and is woken when the task finishes",
        "Use the Agent tool, with run_in_background set to true, to start a general-purpose sub-agent with exactly these instructions: 'Start the command `sleep 8 && echo bg-done` with the Bash tool, with run_in_background set to true. Do not wait for it and do not check on it: end your turn right away by replying only the word started. Later, when you are notified that the background command finished, reply with its output.' Then end your turn. When you are notified that the sub-agent has stopped, run `sleep 12` yourself with the Bash tool, in the foreground, and then reply with one word.",
        _subagent_woken,
        args=("--allowedTools", "Agent", "Bash(sleep:*)", "Bash(echo:*)"),
    ),
    Scenario(
        "mcp-json",
        "an MCP tool call to the in-tree reference server",
        f"Call the echo tool of the {MCP_SERVER} MCP server with the text hi. Reply with one word.",
        _mcp,
        mcp=True,
    ),
    Scenario(
        "api-error-json",
        "a request for a model that does not exist",
        "Reply with one word.",
        _api_error,
        env=JSON,
        model="claude-fd-does-not-exist",
        may_fail=True,
    ),
    Scenario(
        "effort-json",
        "a Bash call on a model with effort levels, at --effort high",
        "Run `echo recorded` with the Bash tool. Reply with one word.",
        _effort,
        args=("--effort", "high", "--allowedTools", "Bash(echo:*)"),
    ),
    Scenario(
        "call-overloaded-json",
        "a request refused twice with HTTP 529 and then answered",
        TEXT_PROMPT,
        _answered,
        fault=overload(2),
    ),
    Scenario(
        "call-gives-up-json",
        "a request refused with HTTP 529 until Claude Code gives up, on a model id with a context tag",
        TEXT_PROMPT,
        _api_error,
        env={**JSON_PROMPTS, "CLAUDE_CODE_MAX_RETRIES": "1"},
        # Later models have the large window without the tag.
        model="claude-sonnet-4-6[1m]",
        fault=overload(None),
        may_fail=True,
    ),
    Scenario(
        "stream-broken-json",
        "a streamed reply whose connection is lost after its first text, and the next attempt",
        TEXT_PROMPT,
        _broken,
        fault=CUT,
    ),
    Scenario(
        "stream-cancelled-json",
        "a streamed reply that is interrupted after its first text",
        TEXT_PROMPT,
        _cancelled,
        fault=HOLD,
        interrupt=True,
        may_fail=True,
    ),
    Scenario(
        "tool-names-json",
        "an MCP tool call with OTEL_LOG_TOOL_NAMES in place of OTEL_LOG_TOOL_DETAILS, and the host in the resource",
        f"Call the echo tool of the {MCP_SERVER} MCP server with the text {MARKER}. Then reply with only the word done.",
        _tool_names,
        env={
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
            "OTEL_LOG_TOOL_NAMES": "1",
            "OTEL_RESOURCE_INCLUDE_HOST": "1",
        },
        mcp=True,
    ),
    Scenario(
        "auto-mode-json",
        "auto mode judging tool calls of the session and of a sub-agent",
        "First run `mkdir made-here` with the Bash tool. Then use the Agent tool to start a general-purpose sub-agent whose only job is to run `mkdir made-by-child` with the Bash tool. Then reply with one word.",
        _auto,
        args=("--permission-mode", "auto"),
    ),
]


def _dropped(name: Any, attrs: dict[str, Any]) -> bool:
    """A log record that describes the recording machine and maps to
    nothing: managed settings, bundled plugins, claude.ai connectors."""
    if name in DROPPED_EVENTS:
        return True
    return (
        name == "claude_code.mcp_server_connection"
        and attrs.get("server_scope") == "claudeai"
    )


# -- running a copy of Claude Code ---------------------------------------------


def check_program(program: Path) -> None:
    """Refuse to run the developer's own Claude Code, which has their login,
    settings and plugins, and may update itself: any ``claude`` on PATH, or
    a program in a folder of the native installer."""
    if not program.is_file() or not os.access(program, os.X_OK):
        raise SystemExit(f"no such program: {program}")
    real = program.resolve()
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        installed = Path(folder, "claude")
        if installed.is_file() and installed.samefile(real):
            raise SystemExit(f"{program} is a claude on your PATH; name a copy")
    home = Path.home()
    for folder in (".local/share/claude", ".local/bin", ".claude"):
        for path in (Path(os.path.abspath(program)), real):
            for place in (home / folder, (home / folder).resolve()):
                if place in path.parents:
                    raise SystemExit(
                        f"{program} is in {place}, where your own Claude Code is; name a copy"
                    )
    with real.open("rb") as f:
        if f.read(2) == b"MZ":
            # WSL starts one under the Windows user's account and settings,
            # whatever HOME says here.
            raise SystemExit(f"{program} is a Windows executable")


@dataclass(frozen=True)
class Place:
    """The folders of one run, and its environment."""

    root: Path
    home: Path
    config: Path
    work: Path
    temp: Path

    def env(self) -> dict[str, str]:
        """Built from nothing, so no variable of the caller's (a Claude
        Code session it runs inside, Flightdeck, OpenTelemetry) gets in."""
        return {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "CLAUDE_CODE_TMPDIR": str(self.temp),
            "TMPDIR": str(self.temp),
            "DISABLE_UPDATES": "1",
            "PATH": "/usr/bin:/bin",
            "SHELL": "/bin/bash",
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            # A local time tells where a recording was made.
            "TZ": "UTC",
        }

    def stand_ins(self) -> dict[str, str]:
        """What the scrubber replaces beside the working directory."""
        return {
            str(self.config): "/home/user/.claude",
            str(self.home): "/home/user",
            dashed(self.home): "-home-user",
            str(self.temp): "/tmp",
            dashed(self.temp): "-tmp",
            str(self.root): "/tmp/sandbox",
            dashed(self.root): "-tmp-sandbox",
        }


@contextlib.contextmanager
def throwaway() -> Iterator[Place]:
    root = Path(tempfile.mkdtemp(prefix="fd-otlp-record-")).resolve()
    try:
        if Path.home().resolve() in root.parents:
            # Claude Code reads CLAUDE.md and .claude in every folder above.
            raise SystemExit("the temporary directory is in your home; set TMPDIR")
        place = Place(root, *(root / n for n in ("home", "config", "work", "tmp")))
        for folder in (place.home, place.config, place.work, place.temp):
            folder.mkdir()
        yield place
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run(
    argv: Sequence[str],
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
    interrupt: threading.Event | None = None,
) -> tuple[int, str, str]:
    """Run a program to its end and return its exit status and output.
    When ``interrupt`` is set, the program gets one SIGINT, as from Ctrl-C.
    After ``timeout`` seconds it is killed and ``TimeoutExpired`` raised;
    whatever it left running in its process group is killed too."""
    # Files, not pipes: a child that outlives it would keep a pipe open.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            argv,
            env=dict(env),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if interrupt is not None and interrupt.is_set():
                    process.send_signal(signal.SIGINT)
                    interrupt = None
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired([argv[0]], timeout)
                time.sleep(POLL_SECS)
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        texts = []
        for stream in (out, err):
            stream.seek(0)
            texts.append(stream.read().decode("utf-8", errors="replace"))
        return process.returncode, texts[0], texts[1]


def _mcp_args(work: Path) -> list[str]:
    config = work / "mcp.json"
    server = {
        "command": PYTHON,
        "args": ["-m", "playground._mcp_reference_server"],
        "env": {"PYTHONPATH": str(REPO)},
    }
    config.write_text(json.dumps({"mcpServers": {MCP_SERVER: server}}))
    return ["--mcp-config", str(config), "--allowedTools", MCP_ECHO]


def _seen(requests: Sequence[Record]) -> Seen:
    records = log_records(requests)
    keys: set[str] = set()
    for request in requests:
        if request["content_type"] == "application/json":
            for resource in json.loads(request["body"]).get("resourceLogs", []):
                attributes = resource.get("resource", {}).get("attributes", [])
                keys |= {a["key"] for a in attributes}
    return Seen(sorted(records, key=lambda r: int(r.get("event.sequence") or 0)), keys)


def _outcome(status: int, stdout: str) -> Record:
    """What Claude Code itself said about a run (``--output-format json``):
    the exit status, the session, its cost and its token counts by model."""
    out: Record = {"exit_code": status}
    try:
        result = json.loads(stdout)
    except ValueError:
        return out
    for key in ("session_id", "is_error", "total_cost_usd", "modelUsage"):
        if key in result:
            out[key] = result[key]
    return out


def record(scenario: Scenario, claude: Path, version: str, out_dir: Path) -> Record:
    """Record one scenario and return how its run ended."""
    receiver = Recorder()
    receiver.start()
    proxy = FaultProxy(MARKER, scenario.fault) if scenario.fault else None
    try:
        with proxy or contextlib.nullcontext(), throwaway() as place:
            settings = {
                **BASE_ENV,
                **scenario.env,
                "OTEL_EXPORTER_OTLP_ENDPOINT": receiver.endpoint,
            }
            if proxy:
                settings["ANTHROPIC_BASE_URL"] = proxy.url
            command = [
                "claude",
                "-p",
                scenario.prompt,
                "--model",
                scenario.model,
                "--output-format",
                "json",
                "--setting-sources",
                "project",
                *(_mcp_args(place.work) if scenario.mcp else ()),
                *scenario.args,
            ]
            status, stdout, stderr = run(
                [str(claude), *command[1:]],
                {
                    **place.env(),
                    **settings,
                    "ANTHROPIC_API_KEY": os.environ["ANTHROPIC_API_KEY"],
                },
                place.work,
                SCENARIO_TIMEOUT_SECS,
                proxy.held if proxy and scenario.interrupt else None,
            )
            if status != 0 and not scenario.may_fail:
                raise SystemExit(
                    f"scenario {scenario.name} failed ({status}): {(stderr or stdout)[-2000:]}"
                )
            receiver.wait_quiet(QUIET_SECS, QUIET_DEADLINE_SECS)
            requests = list(receiver.requests)
            seen = _seen(requests)
            missing = scenario.expect(seen)
            if proxy and proxy.faults < (proxy.fault.times or 1):
                missing = missing or f"only {proxy.faults} requests got the fault"
            if missing:
                raise SystemExit(
                    f"scenario {scenario.name} not written: {missing}. If the model "
                    "did not do what was asked, run it again"
                )
            extra = {**place.stand_ins(), receiver.endpoint: RECORDED_ENDPOINT}
            if proxy:
                extra[proxy.url] = RECORDED_PROXY
            scrub = scrubber(place.work, PYTHON, extra=extra)
            outcome = _outcome(status, stdout)
            if proxy:
                outcome["requests_with_the_fault"] = proxy.faults
            manifest: Record = {
                "scenario": scenario.name,
                "about": scenario.about,
                "agent": "claude-code",
                "version": version,
                "system": f"{platform.system()} {platform.machine()}",
                "source": "recorded",
                "content": "OTEL_LOG_USER_PROMPTS" in scenario.env,
                "commands": [[scrub(a) for a in command]],
                "env": {k: scrub(v) for k, v in settings.items()},
                "runs": [outcome],
            }
            reducer = reducer_of(CLAUDE_CODE, manifest)
            write_scenario(
                requests, out_dir, manifest, scrub, _dropped, reducer=reducer
            )
            return {
                **outcome,
                "records": dict(
                    Counter(str(r.get("event.name")) for r in seen.records)
                ),
            }
    finally:
        receiver.shutdown()
        receiver.server_close()


def _version(claude: Path) -> str:
    with throwaway() as place:
        _, out, _ = run(
            [str(claude), "--version"], place.env(), place.work, VERSION_TIMEOUT_SECS
        )
    match = re.match(r"(\d+\.\d+\.\d+)", out)
    if not match:
        raise SystemExit(f"cannot read the Claude Code version from {out!r}")
    return match.group(1)


def clear(root: Path) -> None:
    """Delete a version's recorded scenarios. One edited by hand stays: no
    run brings it back."""
    for manifest in root.glob("*/manifest.json"):
        if json.loads(manifest.read_text()).get("source") == "recorded":
            shutil.rmtree(manifest.parent)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--claude",
        type=Path,
        default=os.environ.get("FD_RECORD_CLAUDE"),
        help="a copy of Claude Code (or FD_RECORD_CLAUDE)",
    )
    parser.add_argument("scenarios", nargs="*")
    args = parser.parse_args(argv)
    known = {s.name: s for s in SCENARIOS}
    unknown = sorted(set(args.scenarios) - known.keys())
    if unknown:
        parser.error(f"unknown scenarios {unknown}; known: {sorted(known)}")
    if args.claude is None:
        parser.error("name a copy of Claude Code with --claude or FD_RECORD_CLAUDE")
    check_program(args.claude)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        parser.error("ANTHROPIC_API_KEY is not set; a throwaway home has no login")
    claude = args.claude.resolve()
    version = _version(claude)
    root = FIXTURES / f"claude-code-{version}"
    if not args.scenarios:
        clear(root)
    for scenario in [known[n] for n in args.scenarios] or SCENARIOS:
        shutil.rmtree(root / scenario.name, ignore_errors=True)
        outcome = record(scenario, claude, version, root / scenario.name)
        print(f"recorded {scenario.name}: {json.dumps(outcome)}", flush=True)
    print(f"wrote {root}")


if __name__ == "__main__":
    main()
