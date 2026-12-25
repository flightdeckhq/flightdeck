"""Recording Claude Code never touches the developer's own, fails requests
only where a scenario asks for it, and writes no recording that does not
show its scenario.

tests/otlp/record_claude_code.py runs a copy of Claude Code; here a small
script stands in for it, and a stub for the Anthropic API behind
tests/otlp/anthropic_fault_proxy.py. No model and no network. It also holds
the tests of tests/otlp/compare_recordings.py. Skipped where
opentelemetry-proto, which the recorder needs, is missing.
"""

from __future__ import annotations

import http.client
import http.server
import json
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("opentelemetry.proto")
if sys.platform == "win32":
    pytest.skip("the recorder runs on Linux and macOS", allow_module_level=True)

from ..otlp import compare_recordings, fixture_checks  # noqa: E402
from ..otlp import record_claude_code as rec  # noqa: E402
from ..otlp.anthropic_fault_proxy import (  # noqa: E402
    CUT,
    HOLD,
    Fault,
    FaultProxy,
    overload,
)

RECORDED = rec.FIXTURES / "claude-code-2.1.358"
# Bounds a program or a request that hangs; each ends at once.
LIMIT_SECS = 30.0


def _program(path: Path, body: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


# -- which program is run ------------------------------------------------------


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home of a developer whose own claude is on PATH."""
    home = tmp_path / "home"
    own = _program(home / "npm" / "lib" / "cli")
    (home / "npm" / "bin").mkdir()
    (home / "npm" / "bin" / "claude").symlink_to(own)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home / "npm" / "bin"))
    return tmp_path


def test_the_claude_on_path_is_refused_under_any_name(machine: Path) -> None:
    link = machine / "copies" / "claude-2"
    link.parent.mkdir()
    link.symlink_to(machine / "home" / "npm" / "lib" / "cli")
    for path in (
        machine / "home" / "npm" / "bin" / "claude",
        machine / "home" / "npm" / "lib" / "cli",
        link,
    ):
        with pytest.raises(SystemExit, match="on your PATH"):
            rec.check_program(path)


def test_a_second_claude_on_path_is_refused(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An npm install that another claude hides, as a stand-in does."""
    first = _program(machine / "stand-in" / "claude")
    npm = machine / "home" / "npm" / "bin"
    gone = machine / "gone"
    monkeypatch.setenv("PATH", f"{gone}:{first.parent}:{npm}")
    with pytest.raises(SystemExit, match="on your PATH"):
        rec.check_program(npm / "claude")


@pytest.mark.parametrize(
    "place", [".local/share/claude/versions/2.1.358", ".local/bin/claude", ".claude/x"]
)
def test_an_installed_claude_is_refused(machine: Path, place: str) -> None:
    installed = _program(machine / "home" / place)
    link = machine / "claude"
    link.symlink_to(installed)
    for path in (installed, link):
        with pytest.raises(SystemExit, match="your own Claude Code"):
            rec.check_program(path)


def test_a_link_in_an_install_folder_is_refused_whatever_it_names(
    machine: Path,
) -> None:
    link = machine / "home" / ".local" / "bin" / "other"
    link.parent.mkdir(parents=True)
    link.symlink_to(_program(machine / "copies" / "claude"))
    with pytest.raises(SystemExit, match="your own Claude Code"):
        rec.check_program(link)


def test_only_a_copy_that_can_run_here_is_accepted(machine: Path) -> None:
    copy = _program(machine / "copies" / "claude")
    rec.check_program(copy)
    copy.chmod(0o644)
    with pytest.raises(SystemExit, match="no such program"):
        rec.check_program(copy)
    windows = machine / "copies" / "claude.exe"
    windows.write_bytes(b"MZ\x90\x00")
    windows.chmod(0o755)
    with pytest.raises(SystemExit, match="Windows executable"):
        rec.check_program(windows)


def test_the_recorder_has_no_default_program_and_needs_a_key(
    machine: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran = machine / "ran"
    copy = _program(machine / "claude", f"open({str(ran)!r}, 'w')")
    monkeypatch.delenv("FD_RECORD_CLAUDE", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for argv, said in (
        ([], "name a copy of Claude Code"),
        (["--claude", str(copy)], "ANTHROPIC_API_KEY is not set"),
        (["--claude", str(copy), "no-such-json"], "unknown scenarios"),
    ):
        with pytest.raises(SystemExit):
            rec.main(argv)
        assert said in capsys.readouterr().err
    assert not ran.exists()


# -- one run -------------------------------------------------------------------

# What a stand-in for Claude Code does: export one log record that holds its
# environment and folders, as a resource with the machine's identity.
EXPORT_ENVIRONMENT = """
import json, os, sys, urllib.request

def text(key, value):
    return {"key": key, "value": {"stringValue": value}}

record = {
    "timeUnixNano": "1",
    "body": {"stringValue": "claude_code.api_request"},
    "attributes": [
        text("event.name", "api_request"),
        text("event.sequence", "1"),
        text("variables", " ".join(sorted(os.environ))),
        text("home", os.environ["HOME"]),
        text("config", os.environ["CLAUDE_CONFIG_DIR"]),
        text("cwd", os.getcwd()),
        text("updates", os.environ["DISABLE_UPDATES"]),
    ],
}
resource = {"attributes": [text("host.id", "8f" * 16), text("host.name", "box-7")]}
body = {"resourceLogs": [{"resource": resource, "scopeLogs": [{"logRecords": [record]}]}]}
request = urllib.request.Request(
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] + "/v1/logs",
    data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json"},
)
urllib.request.urlopen(request, timeout=10).read()
print(json.dumps({"session_id": "s", "total_cost_usd": 0.5, "result": "not kept"}))
"""


@pytest.fixture
def recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Callable[[rec.Seen], str]], Path]:
    """Record one scenario with the stand-in; returns its folder."""
    monkeypatch.setattr(rec, "QUIET_SECS", 0.0)
    for name, value in {
        "ANTHROPIC_API_KEY": "stand-in-key-of-the-test",
        "ANTHROPIC_AUTH_TOKEN": "x",
        "CLAUDE_CODE_SESSION_ID": "x",
        "CLAUDE_EFFORT": "x",
        "CLAUDECODE": "1",
        "FLIGHTDECK_SERVER": "http://127.0.0.1:4000",
        "FLIGHTDECK_TOKEN": "x",
        "OTEL_RESOURCE_ATTRIBUTES": "x=y",
        "XDG_CONFIG_HOME": "/x",
    }.items():
        monkeypatch.setenv(name, value)
    program = _program(tmp_path / "claude", EXPORT_ENVIRONMENT)

    def record(expect: Callable[[rec.Seen], str]) -> Path:
        scenario = rec.Scenario("probe", "a probe", "the prompt", expect, env=rec.JSON)
        out = tmp_path / "claude-code-9.9.9" / "probe"
        rec.record(scenario, program, "9.9.9", out)
        return out

    return record


def test_a_run_gets_a_home_of_its_own_and_nothing_inherited(
    recording: Callable[..., Path],
) -> None:
    seen: list[rec.Seen] = []
    recording(lambda s: seen.append(s) or "")
    (record,) = seen[0].records
    variables = set(record["variables"].split())
    assert variables >= {"HOME", "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY"}
    assert not variables & {
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_EFFORT",
        "CLAUDECODE",
        "FLIGHTDECK_SERVER",
        "FLIGHTDECK_TOKEN",
        "OTEL_RESOURCE_ATTRIBUTES",
        "XDG_CONFIG_HOME",
    }
    assert record["updates"] == "1"
    for folder in (record["home"], record["config"], record["cwd"]):
        assert Path.home() not in Path(folder).parents
        # Deleted with the run.
        assert not Path(folder).exists()


def test_a_recording_names_no_folder_or_machine_and_says_how_it_was_made(
    recording: Callable[..., Path],
) -> None:
    out = recording(lambda seen: "")
    doc = json.loads((out / "001-logs.json").read_text())
    resource = doc["resourceLogs"][0]
    values = {
        a["key"]: a["value"]["stringValue"]
        for a in [
            *resource["resource"]["attributes"],
            *resource["scopeLogs"][0]["logRecords"][0]["attributes"],
        ]
    }
    assert values["host.id"] == fixture_checks.PLACEHOLDERS["host.id"] == "0" * 32
    assert values["host.name"] == "host"
    assert values["home"] == "/home/user"
    assert values["config"] == "/home/user/.claude"
    assert values["cwd"] == "/home/user/project"
    text = (out / "manifest.json").read_text()
    manifest = json.loads(text)
    assert fixture_checks.manifest_problems(out) == []
    assert manifest["content"] is False
    assert manifest["commands"][0][:3] == ["claude", "-p", "the prompt"]
    assert manifest["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4318"
    assert manifest["runs"] == [
        {"exit_code": 0, "session_id": "s", "total_cost_usd": 0.5}
    ]
    assert "stand-in-key-of-the-test" not in text


def test_a_host_id_that_is_no_placeholder_is_a_leak(tmp_path: Path) -> None:
    path = tmp_path / "001-logs.json"
    path.write_text(
        json.dumps({"a": [{"key": "host.id", "value": {"stringValue": "8f" * 16}}]})
    )
    assert fixture_checks.problems(path) == [
        "001-logs.json: host.id is not its placeholder"
    ]


def test_a_recording_that_does_not_show_its_scenario_is_not_written(
    recording: Callable[..., Path], tmp_path: Path
) -> None:
    with pytest.raises(SystemExit, match="probe not written: nothing to see"):
        recording(lambda seen: "nothing to see")
    assert not (tmp_path / "claude-code-9.9.9").exists()


def test_a_program_that_hangs_is_killed_with_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time limit is over as soon as the child runs, however long that
    takes on a loaded machine."""
    started = tmp_path / "child"
    program = _program(
        tmp_path / "claude",
        "import subprocess, time\n"
        "child = subprocess.Popen(['/bin/sleep', '600'])\n"
        f"open({str(started)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(600)\n",
    )

    def clock() -> float:
        running = started.exists() and started.read_text()
        return time.monotonic() + (LIMIT_SECS if running else 0)

    monkeypatch.setattr(rec, "time", SimpleNamespace(monotonic=clock, sleep=time.sleep))
    with pytest.raises(rec.subprocess.TimeoutExpired):
        rec.run([str(program)], {}, tmp_path, timeout=LIMIT_SECS)
    pid = started.read_text()
    deadline = time.monotonic() + LIMIT_SECS
    while _alive(pid):
        assert time.monotonic() < deadline, "the child is still running"
        time.sleep(0.05)


def _alive(pid: str) -> bool:
    """Whether a process runs (a zombie does not)."""
    state = rec.subprocess.run(
        ["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_an_interrupted_program_ends_by_itself(tmp_path: Path) -> None:
    """One SIGINT, once the event is set, and its own exit status."""
    ready = threading.Event()
    program = _program(
        tmp_path / "claude",
        "import sys, time\n"
        "try:\n"
        "    open('ready', 'w').close()\n"
        "    time.sleep(600)\n"
        "except KeyboardInterrupt:\n"
        "    print('interrupted')\n"
        "    sys.exit(3)\n",
    )

    def when_ready() -> None:
        while not (tmp_path / "ready").exists():
            time.sleep(0.02)
        ready.set()

    threading.Thread(target=when_ready, daemon=True).start()
    status, out, _ = rec.run([str(program)], {}, tmp_path, LIMIT_SECS, ready)
    assert (status, out) == (3, "interrupted\n")


# -- what each scenario must show ----------------------------------------------


def _load(scenario: str) -> rec.Seen:
    folder = RECORDED / scenario
    manifest = json.loads((folder / "manifest.json").read_text())
    return rec._seen(
        [{**r, "body": (folder / r["file"]).read_bytes()} for r in manifest["requests"]]
    )


def _without(**attributes: str) -> Callable[[rec.Seen], None]:
    """Take the records with these attributes out."""

    def change(seen: rec.Seen) -> None:
        seen.records = [
            r
            for r in seen.records
            if any(str(r.get(k.replace("__", "."))) != v for k, v in attributes.items())
        ]

    return change


def _set(key: str, value: Any) -> Callable[[rec.Seen], None]:
    """Give every record that has the attribute another value."""

    def change(seen: rec.Seen) -> None:
        for r in seen.records:
            if key in r:
                r[key] = value

    return change


def _all_cut_short(seen: rec.Seen) -> None:
    for r in seen.records:
        r["request_status"] = "failed"


def _tool_input_sent(seen: rec.Seen) -> None:
    seen.records[-1]["tool_input"] = json.dumps({"text": rec.MARKER})


def _message_sent(seen: rec.Seen) -> None:
    seen.records.append({"event.name": "tool_result", "tool_name": "SendMessage"})


def _no_host(seen: rec.Seen) -> None:
    seen.resource_keys.discard("host.name")


# Per scenario, what makes its recording worthless.
SPOILED: dict[str, list[Callable[[rec.Seen], None]]] = {
    "bash-json-prompts": [_without(success="false"), _without(success="true")],
    "bash-protobuf-gzip": [_without(success="false"), _without(decision="reject")],
    "subagent-json": [_without(event__name="subagent_completed"), _set("agent_id", "")],
    "subagent-resume-json": [_without(event__name="subagent_completed")],
    "subagent-wake-json": [
        _without(event__name="subagent_completed"),
        _without(event__name="user_prompt"),
        _message_sent,
    ],
    "mcp-json": [_without(event__name="tool_result")],
    "api-error-json": [_without(event__name="api_error")],
    "effort-json": [_without(event__name="api_request"), _set("effort", "medium")],
    "call-overloaded-json": [_without(event__name="api_request"), _all_cut_short],
    "call-gives-up-json": [_without(event__name="api_error")],
    "stream-broken-json": [_without(request_status="failed"), _all_cut_short],
    "stream-cancelled-json": [_without(request_status="cancelled")],
    "tool-names-json": [_set("tool_parameters", "{}"), _tool_input_sent, _no_host],
    "auto-mode-json": [_without(event__name="tool_decision")],
}


def test_every_scenario_is_recorded_and_its_check_tested() -> None:
    names = {s.name for s in rec.SCENARIOS}
    assert names == SPOILED.keys()
    # An edited recording is written by hand, from recorded ones.
    committed = {
        p.parent.name: json.loads(p.read_text())
        for p in RECORDED.glob("*/manifest.json")
    }
    assert names == {n for n, m in committed.items() if m["source"] == "recorded"}
    for manifest in committed.values():
        assert names.issuperset(manifest.get("edited_from", []))


def test_recording_a_version_again_keeps_what_was_edited_by_hand(
    tmp_path: Path,
) -> None:
    for name, source in (("a", "recorded"), ("b", "edited recording")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "manifest.json").write_text(json.dumps({"source": source}))
    rec.clear(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["b"]
    rec.clear(tmp_path / "missing")


@pytest.mark.parametrize("scenario", rec.SCENARIOS, ids=lambda s: s.name)
def test_a_recording_that_lacks_its_record_is_refused(scenario: rec.Scenario) -> None:
    """The committed recording shows its scenario, and stops doing so once
    what it is for is taken out."""
    assert scenario.expect(_load(scenario.name)) == ""
    for spoil in SPOILED[scenario.name]:
        seen = _load(scenario.name)
        spoil(seen)
        assert scenario.expect(seen) != ""


# -- the fault proxy -----------------------------------------------------------

REPLY = [
    b'event: message_start\ndata: {"type":"message_start"}\n\n',
    b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"hm"}}\n\n',
    # The first text arrives in two pieces, the second with more behind it.
    b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_',
    b'delta","text":"One"}}\n\nevent: content_block_delta\n',
    b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":" two"}}\n\n',
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
]
WHOLE = b"".join(REPLY)
UP_TO_FIRST_TEXT = WHOLE[: WHOLE.index(b'"One"}}\n\n') + len(b'"One"}}\n\n')]


class _Api(http.server.ThreadingHTTPServer):
    """A stand-in for the Anthropic API that streams REPLY."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ApiHandler)
        self.got: list[tuple[str, str, dict[str, str], bytes]] = []


class _ApiHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Api

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.got.append((self.command, self.path, headers, body))
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("request-id", "req_1")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        for piece in REPLY:
            self.wfile.write(b"%x\r\n%b\r\n" % (len(piece), piece))
            self.wfile.flush()
            if self.path == "/v1/broken":
                self.close_connection = True
                return
        self.wfile.write(b"0\r\n\r\n")

    def do_HEAD(self) -> None:
        self.server.got.append((self.command, self.path, {}, b""))
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def api() -> Iterator[_Api]:
    server = _Api()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _proxy(api: _Api, fault: Fault) -> FaultProxy:
    return FaultProxy("zorblax", fault, f"http://127.0.0.1:{api.server_address[1]}")


def _body(**changes: Any) -> dict[str, Any]:
    """A request of the prompt's own, changed."""
    return {
        "stream": True,
        "tools": [{"name": "Bash"}],
        "messages": [{"role": "user", "content": "say zorblax"}],
        **changes,
    }


def _send(
    proxy: FaultProxy, body: Any = None, path: str = "/v1/messages?beta=true"
) -> tuple[int, bytes, bool]:
    """The status, what arrived, and whether the reply was whole."""
    connection = http.client.HTTPConnection(
        urllib.parse.urlsplit(proxy.url).netloc, timeout=LIMIT_SECS
    )
    try:
        raw = json.dumps(_body() if body is None else body)
        connection.request("POST", path, raw, {"x-api-key": "a-key-of-the-test"})
        reply = connection.getresponse()
        try:
            return reply.status, reply.read(), True
        except http.client.IncompleteRead as cut:
            return reply.status, cut.partial, False
    finally:
        connection.close()


def test_the_proxy_refuses_the_first_requests_and_forwards_the_rest(api: _Api) -> None:
    with _proxy(api, overload(2)) as proxy:
        for _ in range(2):
            status, body, _ = _send(proxy)
            assert status == 529
            assert json.loads(body)["error"]["type"] == "overloaded_error"
        assert api.got == []
        assert _send(proxy) == (200, WHOLE, True)
        assert (proxy.matched, proxy.faults) == (3, 2)
    ((method, path, headers, sent),) = api.got
    assert (method, path) == ("POST", "/v1/messages?beta=true")
    assert headers["x-api-key"] == "a-key-of-the-test"
    assert headers["host"] == f"127.0.0.1:{api.server_address[1]}"
    assert json.loads(sent) == _body()


def test_the_proxy_can_refuse_every_request(api: _Api) -> None:
    with _proxy(api, overload(None)) as proxy:
        assert [_send(proxy)[0] for _ in range(4)] == [529] * 4
    assert api.got == []


def test_the_proxy_cuts_the_first_reply_after_its_first_text(api: _Api) -> None:
    with _proxy(api, CUT) as proxy:
        assert _send(proxy) == (200, UP_TO_FIRST_TEXT, False)
        assert _send(proxy) == (200, WHOLE, True)
        assert (proxy.matched, proxy.faults) == (2, 1)


def test_the_proxy_holds_a_reply_until_it_is_closed(api: _Api) -> None:
    got: list[Any] = []
    with _proxy(api, HOLD) as proxy:
        client = threading.Thread(target=lambda: got.append(_send(proxy)), daemon=True)
        client.start()
        assert proxy.held.wait(LIMIT_SECS)
        # Time enough for the first reply to end, were it not held.
        assert _send(proxy) == (200, WHOLE, True)
        assert got == [] and client.is_alive()
    client.join(LIMIT_SECS)
    assert got == [(200, UP_TO_FIRST_TEXT, False)]


@pytest.mark.parametrize(
    ("body", "path"),
    [
        (_body(stream=False), "/v1/messages"),
        (_body(tools=[]), "/v1/messages"),
        (_body(messages=[{"role": "user", "content": "quota"}]), "/v1/messages"),
        (_body(system="zorblax", messages=[]), "/v1/messages"),
        (_body(), "/v1/messages/count_tokens"),
        ([1], "/v1/messages"),
    ],
    ids=["not streamed", "no tools", "no marker", "marker elsewhere", "route", "list"],
)
@pytest.mark.parametrize("fault", [overload(1), CUT], ids=["overload", "cut"])
def test_a_request_that_is_not_the_prompt_s_uses_no_fault_up(
    api: _Api, fault: Fault, body: Any, path: str
) -> None:
    with _proxy(api, fault) as proxy:
        assert _send(proxy, body, path) == (200, WHOLE, True)
        assert (proxy.matched, proxy.faults) == (0, 0)
        status, _, whole = _send(proxy)
        assert status == 529 or not whole


def test_the_proxy_prints_nothing_whatever_the_api_does(
    api: _Api, capfd: pytest.CaptureFixture[str]
) -> None:
    """The key passes through it: a HEAD, a reply the API itself breaks off
    and an API that is gone leave nothing in the output."""
    with _proxy(api, CUT) as proxy:
        address = urllib.parse.urlsplit(proxy.url).netloc
        connection = http.client.HTTPConnection(address, timeout=LIMIT_SECS)
        connection.request("HEAD", "/api/hello")
        assert connection.getresponse().status == 200
        connection.close()
        status, body, whole = _send(proxy, path="/v1/broken")
        assert (status, body, whole) == (200, REPLY[0], False)
        proxy.upstream = urllib.parse.urlsplit("http://127.0.0.1:1")
        assert _send(proxy)[0] == 502
    captured = capfd.readouterr()
    assert captured.out + captured.err == ""


# -- the comparison ------------------------------------------------------------


def _attributes(values: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "key": k,
            "value": {"intValue": str(v)} if type(v) is int else {"stringValue": v},
        }
        for k, v in values.items()
    ]


def _version(root: Path, name: str, scope: str, records: list[dict[str, Any]]) -> Path:
    """A version directory with one scenario of JSON log records."""
    scenario = root / name / "probe-json"
    scenario.mkdir(parents=True)
    resource = {
        "resource": {"attributes": _attributes({"service.name": "secret-service"})},
        "scopeLogs": [
            {
                "scope": {"name": "probe", "version": scope},
                "logRecords": [
                    {"body": {"stringValue": "secret-body"}, "attributes": a}
                    for a in map(_attributes, records)
                ],
            }
        ],
    }
    (scenario / "001-logs.json").write_text(json.dumps({"resourceLogs": [resource]}))
    (scenario / "manifest.json").write_text(
        json.dumps(
            {
                "requests": [
                    {
                        "file": "001-logs.json",
                        "path": "/v1/logs",
                        "content_type": "application/json",
                    }
                ]
            }
        )
    )
    return scenario.parent


def test_the_comparison_names_keys_and_never_a_value(tmp_path: Path) -> None:
    old = _version(
        tmp_path,
        "agent-1",
        "1",
        [
            {"event.name": "call", "gone": "secret-1", "tokens": "secret-2"},
            {"event.name": "retired", "x": "secret-3"},
        ],
    )
    new = _version(
        tmp_path,
        "agent-2",
        "2",
        [
            {"event.name": "call", "added": "secret-4", "tokens": 5},
            {"event.name": "novel", "y": "secret-5"},
            {"z": "secret-6"},
        ],
    )
    (new / "only-new" / "x").mkdir(parents=True)
    (new / "only-new" / "manifest.json").write_text('{"requests": []}')
    lines = compare_recordings.compare(old, new)
    assert lines == [
        "agent-1 -> agent-2",
        "",
        "probe-json:",
        "  + record (no event name) (z)",
        "  + record call: added",
        "  - record call: gone",
        "  ~ record call: tokens string -> int",
        "  + record novel (event.name, y)",
        "  - record retired",
        "  + scopes: probe 2",
        "  - scopes: probe 1",
        "",
        "only in agent-2: only-new",
    ]


def test_a_key_that_changed_on_every_record_is_named_once(tmp_path: Path) -> None:
    names = ("call", "prompt")
    old = _version(
        tmp_path, "agent-1", "1", [{"event.name": n, "who": "x"} for n in names]
    )
    new = _version(
        tmp_path,
        "agent-2",
        "1",
        [{"event.name": n, "plan": "x"} for n in names]
        + [{"event.name": "call", "speed": "x"}],
    )
    assert compare_recordings.compare(old, new)[3:] == [
        "  + every record in both: plan",
        "  - every record in both: who",
        "  + record call: speed",
    ]


def test_a_version_compared_with_itself_shows_no_difference() -> None:
    """Over the real recordings, whose logs, spans and metrics are read in
    both encodings."""
    lines = compare_recordings.compare(RECORDED, RECORDED)
    scenarios = list(RECORDED.glob("*/manifest.json"))
    assert lines.count("  no difference") == len(scenarios)
    assert len(lines) == 1 + 3 * len(scenarios)
    for scenario in ("bash-json-prompts", "bash-protobuf-gzip"):
        items = compare_recordings.shape(RECORDED / scenario)
        assert "input_tokens" in items["record api_request"]
        assert "span claude_code.llm_request" in items
        assert "type" in items["metric claude_code.token.usage"]


def test_a_span_with_a_value_in_its_name_is_called_by_its_operation() -> None:
    from opentelemetry.proto.trace.v1.trace_pb2 import ScopeSpans

    scope = ScopeSpans()
    for name, operation in (
        ("agent.llm_request", "chat"),
        ("chat secret-model", "chat"),
        ("running tool: secret", ""),
    ):
        span = scope.spans.add(name=name)
        if operation:
            attribute = span.attributes.add(key="gen_ai.operation.name")
            attribute.value.string_value = operation
    span.events.add(name="exception")
    assert [name for name, _ in compare_recordings._spans(scope)] == [
        "span agent.llm_request",
        "span chat",
        "span running...",
        "span running... > event exception",
    ]
