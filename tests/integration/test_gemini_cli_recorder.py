"""The recorder of Gemini CLI keeps only a recording that shows what its
scenario says and that holds nothing of the recording machine, and the
recordings there are still show it.

tests/otlp/record_gemini_cli.py, run here without Gemini CLI: small scripts
stand in for the program. No model and no network.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("opentelemetry.proto")

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "tests" / "otlp"
RECORDED = ROOT / "tests" / "fixtures" / "otlp" / "gemini-cli-0.74.1"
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
import record_gemini_cli as r
name, program, out = sys.argv[1:]
r.QUIET_SECS = 0.0
scenario = next(s for s in r.SCENARIOS if s.name == name)
print(json.dumps(r.record(scenario, Path(program), "0.74.1", Path(out))))
"""
MAIN = """
import sys
from pathlib import Path
import record_gemini_cli as r
r.QUIET_SECS = 0.0
r.FIXTURES = Path(sys.argv[2])
r.main(["--gemini", sys.argv[1], "retry-json"])
"""
# What every scenario says of its own recording, and of one without records.
JUDGE = """
import json, sys
from pathlib import Path
import record_gemini_cli as r
from recorder import log_records
said = {}
for s in r.SCENARIOS:
    folder = Path(sys.argv[1]) / s.name
    m = json.loads((folder / "manifest.json").read_text())
    requests = [{**q, "body": (folder / q["file"]).read_bytes()} for q in m["requests"]]
    hooks = [{**h, "body": (folder / h["file"]).read_bytes()} for h in m["hooks"]]
    sessions = [
        v
        for q in requests
        for res in next(iter(json.loads(q["body"]).values()))
        for v in r._attribute(res["resource"], "session.id")
    ]
    there = m.get("requests_at_the_dotenv_address", 0)
    counts = (len(requests) - there, there)
    records = log_records(requests)
    full = r.Seen(records, hooks, m["runs"], list(dict.fromkeys(sessions)), *counts)
    said[s.name] = [
        s.expect(full),
        s.expect(r.Seen([], [], [{**run, "model_requests": 9} for run in m["runs"]], [], 1, 0)),
        s.about == m["about"],
    ]
print(json.dumps(said))
"""
TERMINAL = """
import sys
from pathlib import Path
import record_gemini_cli as r
from agents import terminal as t
t.SCREEN_LIMIT_SECS, t.SETTLED_SECS, t.BEFORE_ENTER_SECS = float(sys.argv[2]), 0.1, 0.0
with r.Sandbox({"gemini-cli": Path(sys.argv[1])}) as box:
    terminal = r.Terminal(box, ["gemini"], {})
    terminal.shows(r.READY)
    r._ask(terminal, "first prompt", "you said FIRST PROMPT")
    terminal.line("/quit")
    print(terminal.end()[0])
"""

SIGNATURE = "EosY" + "Ab1+/" * 40
RESPONSE_ID = "vQsua7rdB_WnkdUPud-VgA4"
# As it is with prompts off: in no answer's text.
ID_ALONE = "2gsua6jtHZvMvdIP04r78AE"
PROMPT = "You are Gemini CLI, an autonomous CLI agent. " * 20
# A program that does what Gemini CLI does around its model calls: it asks
# the model, runs its hooks, and exports two logs requests, chunked, as
# Node's exporter does.
STAND_IN = f"""#!/usr/bin/python3
import http.client, json, os, subprocess, sys, urllib.parse, urllib.request
if "--version" in sys.argv:
    print("0.74.1")
    sys.exit()
settings = json.load(open(os.environ["GEMINI_CLI_HOME"] + "/.gemini/settings.json"))
assert json.load(open(os.environ["GEMINI_CLI_HOME"] + "/.gemini/trustedFolders.json")) == {{os.getcwd(): "TRUST_FOLDER"}}
telemetry = settings["telemetry"]
url = os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta/models/m:streamGenerateContent"
statuses = []
for _ in range(2):
    try:
        statuses.append(urllib.request.urlopen(url, b"{{}}").status)
    except urllib.error.HTTPError as error:
        statuses.append(error.code)
for event in ("SessionStart", "SessionEnd"):
    hook = settings["hooks"][event][0]["hooks"][0]
    payload = dict(hook_event_name=event, session_id="s", cwd=os.getcwd())
    subprocess.run(["sh", "-c", hook["command"]], input=json.dumps(payload).encode(), check=True)
def value(v):
    if isinstance(v, int):
        return {{"intValue": v}}
    return {{"arrayValue": {{"values": [{{"stringValue": x}} for x in v]}}}} if isinstance(v, list) else {{"stringValue": v}}
def attributes(**kw):
    return [{{"key": k.replace("__", "."), "value": value(v)}} for k, v in kw.items()]
resource = attributes(
    host__name="box-7", process__owner="somebody", session__id="s", installation__id="its-own-id",
    process__command_args=["/usr/bin/node", "--max-old-space-size=7971", "/usr/bin/gemini", *sys.argv[1:], *EXTRA],
)
def send(*records):
    logs = [dict(timeUnixNano="1", observedTimeUnixNano="1", attributes=r) for r in records]
    body = json.dumps({{"resourceLogs": [{{"resource": {{"attributes": resource}}, "scopeLogs": [{{"scope": {{"name": "gemini-cli"}}, "logRecords": logs}}]}}]}}).encode()
    connection = http.client.HTTPConnection(urllib.parse.urlparse(telemetry["otlpEndpoint"]).netloc)
    headers = {{"Content-Type": "application/json", "Transfer-Encoding": "chunked", **telemetry["otlpHeaders"]}}
    connection.request("POST", "/v1/logs", iter([body[:7], body[7:]]), headers, encode_chunked=True)
    assert connection.getresponse().status == 200
answer = '{{"thoughtSignature":"{SIGNATURE}"}}],"responseId":"{RESPONSE_ID}"'
send(attributes(event__name="gemini_cli.api_error", session__id="s", status_code=statuses[0]))
send(
    attributes(event__name="gemini_cli.api_response", session__id="s", response_text=answer, cwd=os.getcwd()),
    attributes(event__name="gen_ai.client.inference.operation.details", session__id="s", gen_ai__response__id="{ID_ALONE}",
               gen_ai__system_instructions=json.dumps([dict(type="text", content="{PROMPT}")], separators=(",", ":"))),
)
print(json.dumps(dict(type="init", session_id="s")))
print(json.dumps(dict(type="result", status="success", stats=dict(total_tokens=7))))
sys.exit(STATUS)
"""


def _python(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=FOLDER,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECS,
    )


def _program(path: Path, extra: str = "[]", status: int = 0) -> Path:
    """The stand-in, in a folder as deep as the real one's."""
    path = path / "bundle" / "gemini.js"
    path.parent.mkdir(parents=True)
    text = STAND_IN.replace("*EXTRA]", f"*{extra}]").replace("STATUS)", f"{status})")
    path.write_text(text)
    path.chmod(0o755)
    return path


def _attributes(node: list[dict[str, Any]]) -> dict[str, Any]:
    return {a["key"]: next(iter(a["value"].values()), None) for a in node}


def test_a_scenario_is_cleaned_and_written(tmp_path: Path) -> None:
    """What Gemini CLI puts in every request, in the places it puts it."""
    out = tmp_path / "gemini-cli-0.74.1" / "retry-json"
    ran = _python(RECORD, "retry-json", str(_program(tmp_path / "pkg")), str(out))
    assert ran.returncode == 0, ran.stderr
    first, second = (
        json.loads((out / f"00{n}-logs.json").read_text())["resourceLogs"][0]
        for n in (1, 2)
    )
    resource = _attributes(first["resource"]["attributes"])
    assert resource["host.name"] == "host"
    assert resource["process.owner"] == "user"
    assert resource["installation.id"] == "00000000-0000-4000-8000-000000000004"
    manifest = json.loads((out / "manifest.json").read_text())
    [command] = manifest["commands"]
    words = [v["stringValue"] for v in resource["process.command_args"]["values"]]
    assert words[1] == "--max-old-space-size=4096"
    assert words[3:] == command[1:]
    assert "note.txt" in command[-1]
    error = _attributes(first["scopeLogs"][0]["logRecords"][0]["attributes"])
    assert error["status_code"] == 503
    answer, details = (
        _attributes(r["attributes"]) for r in second["scopeLogs"][0]["logRecords"]
    )
    assert answer["cwd"] == "/home/user/project"
    assert (
        answer["response_text"]
        == '{"thoughtSignature":"[opaque]"}],"responseId":"response_0001"'
    )
    assert details["gen_ai.response.id"] == "response_0002"
    # The white space around a text is not part of its length.
    said = f"[system prompt: {len(PROMPT.strip())} characters] "
    assert json.loads(details["gen_ai.system_instructions"]) == [
        {"type": "text", "content": said}
    ]
    assert "autonomous" not in "".join(p.read_text() for p in out.rglob("*.json"))
    header = manifest["requests"][0]["attributes_header"]
    assert header.startswith("flightdeck.capture_prompts=true,")
    assert [h["event"] for h in manifest["hooks"]] == ["SessionStart", "SessionEnd"]
    assert manifest["runs"] == [
        {
            "session": "s",
            "status": "success",
            "stats": {"total_tokens": 7},
            "exit_code": 0,
            "model_requests": 2,
        }
    ]
    settings = json.loads(manifest["config"][0])
    assert settings["telemetry"]["otlpEndpoint"] == "http://127.0.0.1:4318"
    assert settings["privacy"] == {"usageStatisticsEnabled": False}


@pytest.mark.parametrize(
    ("scenario", "change", "says"),
    [
        ("terminal-reject-json", {}, "on the terminal|ended before"),
        ("resume-json", {}, "not 1 and 2"),
        ("retry-json", {"status": 3}, "gemini ended with 3"),
        (
            "retry-json",
            {"extra": "['and a prompt of my own']"},
            "a command line the manifest does not state",
        ),
    ],
)
def test_a_run_that_is_not_its_scenario_is_not_written(
    tmp_path: Path, scenario: str, change: dict[str, Any], says: str
) -> None:
    out = tmp_path / "gemini-cli-0.74.1" / scenario
    program = _program(tmp_path / "pkg", **change)
    ran = _python(RECORD, scenario, str(program), str(out))
    assert ran.returncode == 1
    assert any(s in ran.stderr for s in says.split("|")), ran.stderr
    assert not out.exists()


@pytest.mark.parametrize("status", [0, 3])
def test_a_recording_is_replaced_only_by_a_new_one(tmp_path: Path, status: int) -> None:
    out = tmp_path / "fixtures" / "otlp" / "gemini-cli-0.74.1" / "retry-json"
    out.mkdir(parents=True)
    (out / "old").write_text("the recording there is")
    program = _program(tmp_path / "pkg", status=status)
    ran = _python(MAIN, str(program), str(tmp_path / "fixtures"))
    assert ran.returncode == (1 if status else 0), ran.stderr
    assert (out / "old").exists() == bool(status)
    assert (out / "manifest.json").exists() == (not status)


def test_a_refused_sandbox_ends_the_recorder(tmp_path: Path) -> None:
    """The stub model and the receivers are stopped too; a hang ends in
    TimeoutExpired."""
    out = tmp_path / "gemini-cli-0.74.1" / "retry-json"
    ran = _python(RECORD, "retry-json", str(tmp_path / "gone"), str(out))
    assert ran.returncode == 1
    assert "SandboxRefused: no such program" in ran.stderr


CONSOLE = """#!/usr/bin/python3
import os, sys, tty
assert os.isatty(0) and os.environ["TERM"] == "xterm-256color"
assert tuple(os.get_terminal_size()) == (160, 50)
tty.setraw(0)
typed = ""
sys.stdout.write("\\x1b[2J\\x1b]0;a title\\x07Type your \\x1b[31mmessage\\x1b[0m\\r\\n")
while typed != "/quit\\r":
    typed = ""
    while not typed.endswith("\\r"):
        sys.stdout.flush()
        key = os.read(0, 1024).decode()
        typed += key
        sys.stdout.write(key)
    sys.stdout.write(f"\\r\\nyou said {typed.strip().upper()}\\r\\nType your message\\r\\n")
sys.exit(4)
"""


def test_the_terminal_types_reads_and_waits_for_the_end(tmp_path: Path) -> None:
    program = tmp_path / "gemini.js"
    program.write_text(CONSOLE)
    program.chmod(0o755)
    ran = _python(TERMINAL, str(program), "30")
    assert (ran.returncode, ran.stdout) == (0, "4\n"), ran.stderr


def test_a_terminal_that_shows_nothing_is_reported(tmp_path: Path) -> None:
    program = tmp_path / "gemini.js"
    for body, says in (
        ("echo something else; sleep 600", "no 'Type your message'"),
        ("echo bye; exit 1", "gemini ended before 'Type your message'"),
    ):
        program.write_text(f"#!/bin/sh\n{body}\n")
        program.chmod(0o755)
        ran = _python(TERMINAL, str(program), "2")
        assert ran.returncode == 1
        assert says in ran.stderr


# -- the recordings ------------------------------------------------------------


def test_every_recording_still_shows_its_scenario() -> None:
    ran = _python(JUDGE, str(RECORDED))
    assert ran.returncode == 0, ran.stderr
    said = json.loads(ran.stdout)
    assert {p.name for p in RECORDED.iterdir()} == said.keys()
    for name, (full, empty, same_about) in said.items():
        assert full == "", name
        assert empty != "", f"{name} is satisfied by a run without records"
        assert same_about, f"{name}: the manifest describes another recording"


def _logs(scenario: str) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """The resource and the attributes of each log record."""
    for path in sorted((RECORDED / scenario).glob("*-logs.json")):
        for resource in json.loads(path.read_text())["resourceLogs"]:
            named = _attributes(resource["resource"]["attributes"])
            for scope in resource["scopeLogs"]:
                assert scope["scope"]["name"] == "gemini-cli"
                for record in scope["logRecords"]:
                    yield named, _attributes(record["attributes"])


def _tool_errors(scenario: str) -> list[tuple[Any, Any, Any]]:
    return [
        (r.get("decision"), r.get("error_type"), r.get("error"))
        for _, r in _logs(scenario)
        if r["event.name"] == "gemini_cli.tool_call" and not r["success"]
    ]


def test_who_refused_a_tool_can_be_told_apart() -> None:
    """Our hook's sentence comes behind Gemini CLI's own words."""
    denied = "Tool execution blocked: Flightdeck: refused for the recording"
    stopped = "Agent execution stopped by hook: Flightdeck: stopped for the recording"
    assert _tool_errors("mcp-denied-json") == [(None, "policy_violation", denied)]
    assert _tool_errors("stop-json") == [(None, "stop_execution", stopped)]
    assert _tool_errors("terminal-reject-json") == [("reject", None, None)]


def test_a_prompt_that_is_not_logged_is_still_in_the_command_line() -> None:
    manifest = json.loads((RECORDED / "tool-no-content-json/manifest.json").read_text())
    prompt = manifest["commands"][0][-1]
    seen = Counter[str]()
    for resource, record in _logs("tool-no-content-json"):
        seen["in the command line"] += prompt in json.dumps(
            resource["process.command_args"]
        )
        seen["in the record"] += prompt in json.dumps(record)
        seen["system prompts"] += bool(record.get("gen_ai.system_instructions"))
    assert seen["in the command line"] and seen["system prompts"]
    assert not seen["in the record"]
    # Nor in a span or a metric, whose resource has the command line too.
    others = {"traces": "resourceSpans", "metrics": "resourceMetrics"}
    for signal, top in others.items():
        paths = [*(RECORDED / "tool-no-content-json").glob(f"*-{signal}.json")]
        assert paths, signal
        for path in paths:
            for part in json.loads(path.read_text())[top]:
                resource = part.pop("resource")
                assert prompt in json.dumps(resource), path.name
                assert prompt not in json.dumps(part), path.name


_COUNTS = {
    "input": "input_token_count",
    "output": "output_token_count",
    "cache": "cached_content_token_count",
    "thought": "thoughts_token_count",
    "tool": "tool_token_count",
}


def test_the_token_metric_equals_the_sum_of_the_answers() -> None:
    """The metric does not depend on how a mapper reads the records, so a
    mapper's totals can be checked against it."""
    for folder in RECORDED.iterdir():
        called = Counter[str]()
        for _, r in _logs(folder.name):
            if r["event.name"] == "gemini_cli.api_response":
                called.update({t: int(r[k]) for t, k in _COUNTS.items()})
                assert int(r["total_token_count"]) == sum(
                    int(r[k]) for t, k in _COUNTS.items() if t != "cache"
                )
        # Cumulative: the last value of each series of each process counts.
        last: dict[str, tuple[str, int]] = {}
        for path in sorted(folder.glob("*-metrics.json")):
            for resource in json.loads(path.read_text())["resourceMetrics"]:
                pid = _attributes(resource["resource"]["attributes"])["process.pid"]
                for scope in resource["scopeMetrics"]:
                    for metric in scope["metrics"]:
                        if metric["name"] != "gemini_cli.token.usage":
                            continue
                        for point in metric["sum"]["dataPoints"]:
                            of = _attributes(point["attributes"])
                            series = f"{pid} {sorted(of.items())}"
                            last[series] = (of["type"], point["asInt"])
        measured = Counter[str]()
        for kind, count in last.values():
            measured[kind] += count
        assert +measured == +called, folder.name


def test_no_id_of_google_s_is_left() -> None:
    """It stands alone here, where no pattern knows it."""
    ids = {
        r["gen_ai.response.id"]
        for folder in RECORDED.iterdir()
        for _, r in _logs(folder.name)
        if r.get("gen_ai.response.id")
    }
    assert ids and all(i.startswith("response_") for i in ids)
