"""The recorder of GitHub Copilot CLI keeps only a recording that shows what
its scenario says and that holds nothing of the recording machine, and the
exports recorded with it still show it.

tests/agents/record_copilot.py, run here without Copilot: a script stands in
for the program. No model and no network.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("opentelemetry.proto")

from google.protobuf.json_format import MessageToDict  # noqa: E402
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (  # noqa: E402
    ExportTraceServiceRequest,
)

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "tests" / "agents"
EXPORTED = [
    ROOT / "tests" / "fixtures" / "otlp" / f"copilot-{v}"
    for v in ("1.0.129", "1.0.116")
]
# Long enough to start Python and a script a few times on a loaded machine.
TIMEOUT_SECS = 90.0

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the sandbox runs on Linux and macOS"
)

# Everything below runs in a process of its own: ``agents`` is another
# package where the OpenAI Agents SDK is installed.
RECORD = """
import json, sys
from pathlib import Path
import record_copilot as r
name, program, out, base = sys.argv[1:]
r.QUIET_SECS, r.BASE = 0.0, Path(base)
scenario = next(s for s in r.SCENARIOS if s.name == name)
print(json.dumps(r.record(scenario, Path(program), "1.0.129", Path(out))))
"""
MAIN = """
import sys
from pathlib import Path
import record_copilot as r
r.QUIET_SECS, r.BASE = 0.0, Path(sys.argv[3])
r.FIXTURES = Path(sys.argv[2]) / "fixtures"
r.main(["--copilot", sys.argv[1], "shell-tool"])
"""
# Which scenarios a command records and where to, without running any.
CHOICE = """
import sys
from collections import Counter
from pathlib import Path
import record_copilot as r
r.FIXTURES = Path(sys.argv[1])
r._version = lambda copilot: "1.0.129"
def record(scenario, copilot, version, out, bwrap):
    out.mkdir(parents=True)
    (out / "manifest.json").write_text("{}")
    return Counter()
r.record = record
r.main(["--copilot", "copilot", "--stub-only", *sys.argv[2:]])
"""
# What every scenario says of its own export, and of one without spans.
JUDGE = """
import json, sys
from pathlib import Path
import record_copilot as r
folder = Path(sys.argv[1])
version = folder.name.removeprefix("copilot-")
said = {}
for s in (s for s in r.SCENARIOS if s.otlp and version in s.versions):
    seen = r.load(folder / s.name)
    m = json.loads((folder / s.name / "manifest.json").read_text())
    said[s.name] = [r._exported(seen) or s.exports(seen), r._exported(r.Seen({}, [], [])), s.about == m["about"]]
print(json.dumps(said))
"""

SIGNATURE = "EosY" + "Ab1+/" * 40
SHORT = "c2lnbmVk"
REQUEST_ID = "req_011CiNa3gdEhYtHJiGMdvBrA"
# A program that does what Copilot does around its model calls: it runs its
# hooks, asks the model, writes its log late, exports, and unpacks a schema.
STAND_IN = """#!/usr/bin/python3
import json, os, subprocess, sys, urllib.error, urllib.request
from pathlib import Path
if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.129.")
    sys.exit()
assert not {"GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN"} & os.environ.keys()
assert os.environ["COPILOT_OFFLINE"] == "true"
home = Path(os.environ["COPILOT_HOME"])
assert json.loads((home / "config.json").read_text()) == {"trustedFolders": [os.getcwd()]}
folder = home / "session-state" / "s1"
folder.mkdir(parents=True)
hooks = json.loads((home / "hooks/flightdeck.json").read_text())["hooks"]
def hook(event, **payload):
    payload = json.dumps(dict(sessionId="s1", cwd=os.getcwd(), **payload)).encode()
    for h in hooks[event]:
        subprocess.run([h["exec"], *h["args"]], input=payload, check=True)
def ask():
    body = json.dumps({"messages": [{"role": "user", "content": sys.argv[-1]}]}).encode()
    url = os.environ["COPILOT_PROVIDER_BASE_URL"] + "/chat/completions"
    try:
        urllib.request.urlopen(url, body).read()
    except urllib.error.HTTPError as error:
        error.read()
records = []
def log(type, **data):
    n = len(records)
    records.append(dict(id=f"r{n}", timestamp="2026-12-25T14:00:00.000Z", parentId=None, type=type, data=data))
def usage(n):
    log("session.usage_record", usage=dict(accounting=dict(sourceSessionId="s1", sequence=n, usageId="REQUEST_ID"),
        model="m", inputTokens=100, outputTokens=7, cacheReadTokens=40, cacheWriteTokens=10, reasoningTokens=2))
hook("sessionStart", source="new")
hook("userPromptSubmitted", prompt=sys.argv[-1])
log("session.start", sessionId="s1", version=1, producer="p", copilotVersion="1.0.129", startTime="t", context=dict(cwd=os.getcwd()))
log("system.message", role="system", content="You are the GitHub Copilot CLI. Ask GitHub.")
log("user.message", content=sys.argv[-1])
ask()
usage(1)
records.append({**records[-1], "id": "copy", "checkpoint": True})
log("assistant.message", messageId="a", content="", reasoningText="I will read it", reasoningOpaque="SHORT",
    reasoningBlocks=dict(blocks=[dict(type="thinking", thinking="I will", signature="SIGNATURE")]))
hook("preToolUse", toolCallId="call_1", toolName="bash", toolArgs=dict(command="cat note.txt"))
log("tool.execution_start", toolCallId="call_1", toolName="bash")
log("tool.execution_complete", toolCallId="call_1", success=True, result=dict(content="read a" + os.getcwd() + "/note.txt"))
ask()
usage(2)
log("assistant.message", messageId="b", content="bravo line")
total = dict(inputTokens=200, outputTokens=14, cacheReadTokens=80, cacheWriteTokens=20, reasoningTokens=4)
log("session.usage_checkpoint", promptCacheBreakState=[dict(prefixes="hashes")])
log("session.shutdown", shutdownType="routine", modelMetrics=dict(m=dict(requests=dict(count=2), usage=total)))
CHANGE
(folder / "events.jsonl").write_text("".join(json.dumps(r) + "\\n" for r in records) + '{"half')
hook("agentStop")
hook("sessionEnd", reason="complete")
schemas = home.parent / ".cache/copilot/pkg/linux-x64/1.0.129/schemas"
schemas.mkdir(parents=True)
def one(type, *required):
    return dict(properties=dict(type=dict(const=type), data=dict(required=list(required))), required=["id", "timestamp", "type", "data"])
types = {"session.usage_record": ["usage"], "tool.execution_complete": ["toolCallId", "success"]}
types = {r["type"]: types.get(r["type"], []) for r in records if r["type"] != "no.such"}
schema = {"$ref": "#/definitions/E", "definitions": {"E": dict(anyOf=[one(t, *n) for t, n in types.items()])}}
(schemas / "session-events.schema.json").write_text(json.dumps(schema))
sys.exit(STATUS)
"""


def _python(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=FOLDER,
        # A developer's sign-in, which must not reach the program.
        env={**os.environ, "GH_TOKEN": "not-a-token", "GITHUB_TOKEN": "nor-is-this"},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECS,
    )


def _program(folder: Path, change: str = "", status: int = 0) -> Path:
    path = folder / "copilot"
    folder.mkdir()
    text = STAND_IN
    for name, value in {
        "REQUEST_ID": REQUEST_ID,
        "SIGNATURE": SIGNATURE,
        "SHORT": SHORT,
        "CHANGE": change,
        "STATUS": str(status),
    }.items():
        text = text.replace(name, value)
    path.write_text(text)
    path.chmod(0o755)
    return path


def _record(tmp_path: Path, scenario: str, **options: Any) -> tuple[Path, Any]:
    out = tmp_path / "copilot-1.0.129" / scenario
    program = _program(tmp_path / "pkg", **options)
    return out, _python(
        RECORD, scenario, str(program), str(out), str(tmp_path / "boxes")
    )


def test_a_log_is_reduced_and_written(tmp_path: Path) -> None:
    """Under its own name, with the fields and texts the contract lists and
    the machine's paths replaced; the hooks with what they could see. The
    whole log is nowhere when the recorder is done."""
    out, ran = _record(tmp_path, "shell-tool")
    assert ran.returncode == 0, ran.stderr
    log = out / "session-state" / "s1" / "events.jsonl"
    text = log.read_text()
    records = [json.loads(line) for line in text.splitlines()]
    first = {r["type"]: r for r in reversed(records)}
    for kind in ("system.message", "session.usage_checkpoint"):
        assert first[kind]["omitted"] is True and first[kind]["data"] == {}
    data = {kind: r["data"] for kind, r in first.items()}
    assert data["session.start"] == {
        "sessionId": "s1",
        "version": 1,
        "copilotVersion": "1.0.129",
        "startTime": "t",
        "context": {"cwd": "/home/user/project"},
    }
    # The length is that of the text with the stand-in's path.
    assert data["tool.execution_complete"]["result"] == {
        "content": "[tool output: 33 characters]"
    }
    assert data["assistant.message"] == {
        "messageId": "a",
        "content": "",
        "reasoningText": "[model text: 14 characters]",
        "reasoningOpaque": "",
        "reasoningBlocks": {
            "blocks": [
                {
                    "type": "thinking",
                    "thinking": "[model text: 6 characters]",
                    "signature": "",
                }
            ]
        },
    }
    ids = {
        r["data"]["usage"]["accounting"]["usageId"]
        for r in records
        if r["type"] == "session.usage_record"
    }
    assert ids == {"req_" + "0" * 31 + "1"}
    written = [p for p in tmp_path.rglob("*") if p.is_file() and p.name != "copilot"]
    assert log in written
    for secret in (SHORT, SIGNATURE, REQUEST_ID, "I will read it", "Ask GitHub"):
        assert not [p for p in written if secret in p.read_text()]
    assert str(tmp_path) not in text

    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["files"] == [{"file": "session-state/s1/events.jsonl"}]
    assert manifest["requests"] == []
    assert [h["event"] for h in manifest["hooks"]] == [
        "sessionStart",
        "userPromptSubmitted",
        "preToolUse",
        "agentStop",
        "sessionEnd",
    ]
    lines = [sum(h["watched"]["lines"].values()) for h in manifest["hooks"]]
    assert lines == [0, 0, 0, len(records), len(records)]
    counts = {"input": 200, "output": 14, "cache read": 80, "cache write": 20}
    said = {"calls": 2, **counts, "reasoning": 4}
    assert manifest["tokens"] == {"s1": {"usage_records": said, "shutdown": said}}
    assert manifest["runs"] == [{"exit_code": 0, "model_requests": 2}]
    [config] = manifest["config"]
    command = json.loads(config)["hooks"]["preToolUse"][0]
    assert command["args"][:2] == ["/tmp/sandbox/record_hook.py", "/tmp/sandbox/hooks"]


@pytest.mark.parametrize(
    ("scenario", "change", "says"),
    [
        ("shell-tool", {"status": 3}, "copilot ended with 3"),
        ("retry", {}, "not written: no error at the hooks alone"),
        ("mcp-refused", {}, "no result with denied"),
        (
            "shell-tool",
            {"change": "log('no.such')"},
            "no.such is no type of the schema",
        ),
        (
            "shell-tool",
            {"change": "log('tool.execution_complete', success=False)"},
            "tool.execution_complete.data has no toolCallId",
        ),
        (
            "shell-tool",
            {"change": "log('session.new_in_this_version', text='words')"},
            "a record 'session.new_in_this_version'; add it to RECORDS or CUT_DOWN",
        ),
        (
            "shell-tool",
            {
                "change": "records[0]['data']['context']['cwd'] = '/home/' + 'somebody/x'"
            },
            "home directory /home/somebody",
        ),
    ],
)
def test_a_run_that_is_not_its_scenario_or_leaks_is_not_written(
    tmp_path: Path, scenario: str, change: dict[str, Any], says: str
) -> None:
    out, ran = _record(tmp_path, scenario, **change)
    assert ran.returncode == 1, ran.stderr
    assert says in ran.stderr
    assert not out.exists()


@pytest.mark.parametrize("status", [0, 3])
def test_a_recording_is_replaced_only_by_a_new_one(tmp_path: Path, status: int) -> None:
    out = tmp_path / "fixtures" / "agents" / "copilot-1.0.129" / "shell-tool"
    out.mkdir(parents=True)
    (out / "old").write_text("the recording there is")
    program = _program(tmp_path / "pkg", status=status)
    args = str(program), str(tmp_path), str(tmp_path / "boxes")
    ran = _python(MAIN, *args)
    assert ran.returncode == (1 if status else 0), ran.stderr
    assert (out / "old").exists() == bool(status)
    assert (out / "manifest.json").exists() == (not status)


def _written(folder: Path) -> set[str]:
    return {str(p.parent.relative_to(folder)) for p in folder.rglob("manifest.json")}


def test_a_scenario_is_written_to_the_tree_it_belongs_to(tmp_path: Path) -> None:
    ran = _python(CHOICE, str(tmp_path), "--bwrap", str(tmp_path))
    assert ran.returncode == 0, ran.stderr
    names: dict[str, set[str]] = {"otlp": set(), "agents": set()}
    for written in _written(tmp_path):
        tree, version, name = Path(written).parts
        assert version == "copilot-1.0.129"
        names[tree].add(name)
    assert "mcp-json" in names["otlp"] and "shell-tool" in names["agents"]
    assert not names["otlp"] & names["agents"]


WRITE_LOG = """
import json, sys
from pathlib import Path
import record_copilot as r
usage = dict(model="m", accounting=dict(sourceSessionId="s1", sequence=1, usageId="resp_" + "ab" * 16))
record = dict(id="r0", timestamp="t", parentId=None, type="session.usage_record", data=dict(usage=usage))
manifest = json.loads(sys.argv[2])
seen = r.Seen({"s1": {"events.jsonl": [record]}}, [], manifest["runs"])
r.write_log(seen, Path(sys.argv[1]), manifest, r.cleaner(str), True)
"""


def test_the_screen_is_reduced_and_an_id_numbered_once(tmp_path: Path) -> None:
    out = tmp_path / "copilot-1.0.129" / "asked"
    refused = "Flightdeck: refused for the recording"
    manifest = {
        "scenario": "asked",
        "agent": "copilot",
        "version": "1.0.129",
        "system": "Linux x86_64",
        "source": "recorded",
        "content": True,
        "commands": [["copilot"]],
        "runs": [{"exit_code": 0, "question": [refused, "Do you want to?"]}],
    }
    ran = _python(WRITE_LOG, str(out), json.dumps(manifest))
    assert ran.returncode == 0, ran.stderr
    [run] = json.loads((out / "manifest.json").read_text())["runs"]
    assert run["question"] == [refused, "[Copilot text: 15 characters]"]
    [line] = (out / "session-state/s1/events.jsonl").read_text().splitlines()
    accounting = json.loads(line)["data"]["usage"]["accounting"]
    assert accounting["usageId"] == "resp_" + "0" * 31 + "1"


def test_a_place_below_a_developer_s_agents_is_refused(tmp_path: Path) -> None:
    """Copilot reads .claude/agents in every folder above its own."""
    (tmp_path / ".claude" / "agents").mkdir(parents=True)
    out, ran = _record(tmp_path, "shell-tool")
    assert ran.returncode == 1
    assert f"{tmp_path} has ['.claude']" in ran.stderr
    assert not out.exists()


EXPORT = """
import json, sys
import record_copilot as r
from google.protobuf.json_format import MessageToDict, ParseDict
from recorder import SIGNALS
doc, hook = json.loads(sys.argv[1]), json.loads(sys.argv[2])
trace = SIGNALS["/v1/traces"][1]
out = []
for scripted in (True, False):
    request = dict(path="/v1/traces", content_type="application/json", body=json.dumps(doc).encode())
    out.append(json.loads(r.reduced_request(request, scripted)["body"]))
    request |= dict(content_type="application/x-protobuf", body=ParseDict(doc, trace()).SerializeToString())
    out.append(MessageToDict(trace.FromString(r.reduced_request(request, scripted)["body"])))
    out.append(json.loads(r.reduced_hook(dict(body=json.dumps(hook)), scripted)["body"]))
print(json.dumps(out))
"""
DROPPED = "[dropped by the recorder]"


def _export(texts: dict[str, Any]) -> dict[str, Any]:
    attributes = [
        {
            "key": key,
            "value": {
                "stringValue": text
                if isinstance(text, str)
                else json.dumps(text, separators=(",", ":"))
            },
        }
        for key, text in texts.items()
    ]
    return {
        "resourceSpans": [{"scopeSpans": [{"spans": [{"attributes": attributes}]}]}]
    }


def test_an_export_is_kept_without_copilot_s_texts_and_a_real_model_s() -> None:
    """In JSON and in protobuf, and in what the hooks of the run read."""
    prompt = {"role": "user", "parts": [{"type": "text", "content": "the prompt"}]}

    def said(thought: str, command: str, words: str) -> dict[str, Any]:
        call = {"type": "tool_call", "id": "c1", "name": "bash"}
        parts = [
            {"type": "reasoning", "content": thought},
            {**call, "arguments": {"command": command, "lines": [2, command]}},
            {"type": "text", "content": words},
            {"type": "text", "content": "bravo line"},
        ]
        return {"role": "assistant", "parts": parts}

    def texts(own: str, thought: str, command: str, words: str) -> dict[str, Any]:
        message = said(thought, command, words)
        return {
            "gen_ai.system_instructions": [{"type": "text", "content": own}],
            "gen_ai.tool.description": own,
            "gen_ai.input.messages": [prompt, message],
            "gen_ai.output.messages": [message],
            "gen_ai.tool.call.arguments": {"command": command},
            "github.copilot.tool.parameters.command": command,
            "gen_ai.agent.description": words,
            "gen_ai.tool.name": "bash",
            "gen_ai.tool.call.result": {"content": "alpha line"},
        }

    def hook(command: str, words: str) -> dict[str, Any]:
        arguments = {"command": command}
        both = {"toolName": "bash", "toolArgs": arguments, "toolInput": command}
        return {**both, "arguments": arguments, "prompt": "p", "response": words}

    model = "Let me think", "cat note.txt", "I read it"
    given = _export(texts("You are Copilot", *model))
    ran = _python(EXPORT, json.dumps(given), json.dumps(hook(*model[1:])))
    assert ran.returncode == 0, ran.stderr
    scripted_json, scripted_pb, scripted_hook, *real = json.loads(ran.stdout)
    assert scripted_json == scripted_pb == _export(texts(DROPPED, *model))
    assert scripted_hook == hook(*model[1:])
    nothing = _export(texts(DROPPED, DROPPED, DROPPED, DROPPED))
    assert real == [nothing, nothing, hook(DROPPED, DROPPED)]


def test_a_real_model_s_words_under_an_unknown_key_are_dropped() -> None:
    """Of an assistant's message only the keys that name things are kept."""

    def message(words: str) -> dict[str, Any]:
        call = {"type": "tool_call", "id": "c1", "name": "bash"}
        parts = [{**call, "input": {"command": words}}]
        return {"role": "assistant", "content": words, "parts": parts}

    given = _export({"gen_ai.output.messages": [message("I read it")]})
    ran = _python(EXPORT, json.dumps(given), "{}")
    assert ran.returncode == 0, ran.stderr
    real_json, real_pb = json.loads(ran.stdout)[3:5]
    dropped = _export({"gen_ai.output.messages": [message(DROPPED)]})
    assert real_json == real_pb == dropped


# A scenario with a provider, which the stub model stands in for.
WITH_PROVIDER = """
import dataclasses, os, sys
from pathlib import Path
import record_copilot as r
r.QUIET_SECS, r.BASE = 0.0, Path(sys.argv[3])
os.environ["OPENAI_API_KEY"] = "not-a-key"
scenario = next(s for s in r.SCENARIOS if s.name == "shell-tool-openai")
scenario = dataclasses.replace(scenario, otlp=sys.argv[4])
with r.StubModel(r.cat_note, r.second_line) as model:
    r.PROVIDERS["openai"]["COPILOT_PROVIDER_BASE_URL"] = model.base_url
    r.record(scenario, Path(sys.argv[1]), "1.0.129", Path(sys.argv[2]))
"""
SENDS = """
said = [dict(role="assistant", parts=[dict(type="reasoning", content="Let me think")])]
texts = {"gen_ai.system_instructions": "You are Copilot", "gen_ai.output.messages": json.dumps(said)}
attributes = [dict(key=k, value=dict(stringValue=v)) for k, v in texts.items()]
spans = dict(scopeSpans=[dict(spans=[dict(name="chat m", attributes=attributes)])])
metrics = dict(scopeMetrics=[dict(metrics=[dict(name="n")])])
for path, body in dict(traces=dict(resourceSpans=[spans]), metrics=dict(resourceMetrics=[metrics])).items():
    url = os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] + "/v1/" + path
    headers = {"Content-Type": "application/json"}
    urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), headers)).read()
"""


def test_a_run_with_a_provider_is_written_without_its_model_s_words(
    tmp_path: Path,
) -> None:
    out = tmp_path / "copilot-1.0.129" / "shell-tool-openai"
    program = _program(tmp_path / "pkg", change=SENDS)
    args = str(program), str(out), str(tmp_path / "boxes"), "http/json"
    ran = _python(WITH_PROVIDER, *args)
    assert ran.returncode == 0, ran.stderr
    [span] = [span for span, _ in _spans(out, scope=None)]
    said = [{"role": "assistant", "parts": [{"type": "reasoning", "content": DROPPED}]}]
    assert [json.loads(a["value"]["stringValue"]) for a in span["attributes"]] == [
        [{"type": "text", "content": DROPPED}],
        said,
    ]
    [hook] = out.glob("hooks/*-preToolUse.json")
    assert json.loads(hook.read_text())["toolArgs"] == {"command": DROPPED}
    assert not (out / "session-state").exists()


def test_a_log_of_a_provider_s_model_has_none_of_its_words(tmp_path: Path) -> None:
    """But the answer the prompt asks for, also where the model asks for the
    same command as the stub."""
    out = tmp_path / "copilot-1.0.129" / "shell-tool-openai"
    change = "log('assistant.message', messageId='c', content='done')"
    program = _program(tmp_path / "pkg", change=change)
    args = str(program), str(out), str(tmp_path / "boxes"), ""
    ran = _python(WITH_PROVIDER, *args)
    assert ran.returncode == 0, ran.stderr
    [log] = out.glob("session-state/*/events.jsonl")
    records = [json.loads(line) for line in log.read_text().splitlines()]
    said = [r["data"]["content"] for r in records if r["type"] == "assistant.message"]
    assert said == ["", "bravo line", "[model text: 4 characters]"]
    [hook] = out.glob("hooks/*-preToolUse.json")
    assert json.loads(hook.read_text())["toolArgs"] == {
        "command": "[model text: 12 characters]"
    }


# -- the exports ---------------------------------------------------------------

# Every text of more than one word in the spans and the hooks' payloads, so
# that a new recording cannot bring one in unseen. Ours: the prompts and the
# answers of the scenarios, note.txt, and the refusal.
OURS = {
    "Read note.txt with the bash tool, then reply with its second line only.",
    "alpha line\nbravo line\ncharlie line",
    "bravo line",
    "cat note.txt",
    "refuse me",
    "main prompt",
    "main done",
    "outer task",
    "outer done",
    "Run outer",
    "inner task",
    "Run inner",
    "first prompt",
    "second prompt",
    "third prompt",
    "answer one",
    "answer two",
    "answer three",
    "## Summary\n- two prompts",
    "stub error text",
    DROPPED,
}
# What Copilot writes around them or says of a failure: a reader of an
# export has to know these.
_REFUSED = "Denied by preToolUse hook: Flightdeck: refused for the recording"
_KEY_REFUSED = (
    "Authentication failed with provider at http://127.0.0.1:8080/v1 (HTTP 401).\n"
    "  Check your COPILOT_PROVIDER_API_KEY, COPILOT_PROVIDER_API_KEY_COMMAND, "
    "or COPILOT_PROVIDER_BEARER_TOKEN."
)
COPILOT_S = {
    "Model call failed",
    _REFUSED,
    _KEY_REFUSED,
    f"Session error: {_KEY_REFUSED}",
}
_AROUND = re.compile(
    r"<current_datetime>[0-9T:.+-]+</current_datetime>\n\n"
    r"|<shellId: 0 completed with exit code 0>"
)
_SPAN_NAME = re.compile(r"(chat|execute_tool|invoke_agent)( [\w./-]+){1,2}")
_STACK = re.compile(r"Error: \{.*\}(\n +\d+: <unknown>)+")


def _texts(node: Any) -> Iterator[str]:
    """Every string of a tree, and of the JSON inside its strings."""
    if isinstance(node, dict):
        for value in node.values():
            yield from _texts(value)
    elif isinstance(node, list):
        for value in node:
            yield from _texts(value)
    elif isinstance(node, str):
        if node[:1] in ("[", "{") and node != DROPPED:
            yield from _texts(json.loads(node))
        else:
            yield node


@pytest.mark.parametrize("folder", EXPORTED, ids=lambda p: p.name)
def test_a_recording_holds_no_text_that_is_not_listed(folder: Path) -> None:
    unknown = set()
    for path in [*folder.glob("*/hooks/*.json"), *folder.glob("*/*-traces.*")]:
        if path.suffix == ".pb":
            doc: Any = MessageToDict(
                ExportTraceServiceRequest.FromString(path.read_bytes())
            )
        else:
            doc = json.loads(path.read_text())
        for text in _texts(doc):
            bare = _AROUND.sub("", text).strip()
            if (
                re.search(r"\s", bare)
                and bare not in OURS | COPILOT_S
                and not _SPAN_NAME.fullmatch(bare)
                and not _STACK.fullmatch(bare)
            ):
                unknown.add((str(path.relative_to(folder)), len(text)))
    # The text itself is not to be in a log of CI.
    assert not unknown


@pytest.mark.parametrize("folder", EXPORTED, ids=lambda p: p.name)
def test_every_export_still_shows_its_scenario(folder: Path) -> None:
    ran = _python(JUDGE, str(folder))
    assert ran.returncode == 0, ran.stderr
    said = json.loads(ran.stdout)
    assert {p.name for p in folder.iterdir()} == said.keys()
    for name, (full, empty, same_about) in said.items():
        assert full == "", name
        assert empty != "", name
        assert same_about, f"{name}: the manifest describes another recording"


def _manifest(scenario: str) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(
        (EXPORTED[0] / scenario / "manifest.json").read_text()
    )
    return manifest


def _spans(
    folder: Path, scope: str | None = "github.copilot"
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Each span of the JSON exports, with its attributes."""
    for path in sorted(folder.glob("*-traces.json")):
        for resource in json.loads(path.read_text())["resourceSpans"]:
            for scoped in resource["scopeSpans"]:
                assert scoped.get("scope", {}).get("name") == scope
                for span in scoped["spans"]:
                    yield (
                        span,
                        {
                            a["key"]: next(iter(a["value"].values()), None)
                            for a in span["attributes"]
                        },
                    )


def _operations(folder: Path, name: str) -> list[dict[str, Any]]:
    return [a for _, a in _spans(folder) if a.get("gen_ai.operation.name") == name]


_COUNTS = {
    "input": "gen_ai.usage.input_tokens",
    "output": "gen_ai.usage.output_tokens",
    "cache read": "gen_ai.usage.cache_read.input_tokens",
    "cache write": "gen_ai.usage.cache_write.input_tokens",
    "reasoning": "gen_ai.usage.reasoning.output_tokens",
}
JSON_EXPORTS = [folder for v in EXPORTED for folder in sorted(v.glob("*-json"))]


@pytest.mark.parametrize(
    "folder", JSON_EXPORTS, ids=lambda p: f"{p.parent.name}-{p.name}"
)
def test_the_chat_spans_add_up_to_the_log(folder: Path) -> None:
    """Under the names above, and only on `chat` spans: the log is the
    second source of the same numbers. A compaction's call is a `chat` span
    too, and it is in no usage record."""
    manifest = json.loads((folder / "manifest.json").read_text())
    called = Counter[str]()
    for chat in _operations(folder, "chat"):
        called["calls"] += "gen_ai.usage.input_tokens" in chat
        called.update({n: int(chat.get(key) or 0) for n, key in _COUNTS.items()})
    logged = Counter[str]()
    for totals in manifest["tokens"].values():
        logged.update(totals["usage_records"])
    beside = called - logged
    if folder.name == "terminal-two-prompts-json":
        assert beside == {"calls": 1, **beside} and beside["input"] == 100
    else:
        assert not beside
    assert not logged - called


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_without_content_an_mcp_call_has_hashes_for_names() -> None:
    """They are unsalted: whoever knows a server's name can recognise it."""
    [named] = [
        t
        for t in _operations(EXPORTED[0] / "mcp-json", "execute_tool")
        if "error.type" not in t
    ]
    [hashed] = _operations(EXPORTED[0] / "mcp-no-content-json", "execute_tool")
    prefix = "github.copilot.tool.parameters.mcp_"
    assert named["gen_ai.tool.name"] == "reference-echo"
    assert named[f"{prefix}server_name"] == "reference"
    assert named[f"{prefix}tool_name"] == "echo"
    assert named[f"{prefix}server_name_hash"] == _hash("reference")
    assert hashed["gen_ai.tool.name"] == f"{_hash('reference')}/{_hash('echo')}"
    assert hashed[f"{prefix}server_name_hash"] == _hash("reference")
    assert not {f"{prefix}server_name", f"{prefix}tool_name"} & hashed.keys()


@pytest.mark.parametrize(
    "folder", JSON_EXPORTS, ids=lambda p: f"{p.parent.name}-{p.name}"
)
def test_the_host_arrives_in_the_header_only(folder: Path) -> None:
    manifest = json.loads((folder / "manifest.json").read_text())
    content = json.dumps(manifest["content"])
    listed = f"host.name=host,flightdeck.capture_prompts={content}"
    assert {r["attributes_header"] for r in manifest["requests"]} == {listed}
    for request in manifest["requests"]:
        [top] = json.loads((folder / request["file"]).read_text()).values()
        for resource in top:
            keys = {a["key"] for a in resource["resource"]["attributes"]}
            assert "flightdeck.capture_prompts" in keys
            assert "host.name" not in keys


def test_a_conversation_spans_its_traces() -> None:
    """One trace for each prompt, all with the session's id, and the call of
    a compaction in a trace of its own, below no agent."""
    traces: dict[str, list[tuple[str, Any]]] = {}
    for span, found in _spans(EXPORTED[0] / "terminal-two-prompts-json"):
        if operation := found.get("gen_ai.operation.name"):
            parent = span.get("parentSpanId")
            traces.setdefault(span["traceId"], []).append((operation, parent))
            assert (
                found["gen_ai.conversation.id"]
                in _manifest("terminal-two-prompts-json")["tokens"]
            )
    alone = [spans for spans in traces.values() if len(spans) == 1]
    assert len(traces) == 4
    assert alone == [[("chat", alone[0][0][1])]] and not alone[0][0][1]
    for spans in traces.values():
        if spans not in alone:
            assert sorted(o for o, _ in spans) == ["chat", "invoke_agent"]
