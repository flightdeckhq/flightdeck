"""The sandbox real coding agents run in keeps them away from the
developer's own Claude Code, home and Flightdeck.

tests/agents/sandbox.py, stub_model.py and record_hook.py, run here with
shell scripts in place of the agents: no agent, model or network is
involved.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ..agents import record_hook, sandbox, stub_model
from ..agents.sandbox import Sandbox, SandboxRefused

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the sandbox runs on Linux and macOS"
)

# Long enough for a shell script on a loaded machine; a hang fails.
TIMEOUT_SECS = 30.0


def _program(path: Path, body: str = "exit 0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def codex(tmp_path: Path) -> Path:
    return _program(tmp_path / "tools" / "codex", 'echo "home=$HOME codex=$CODEX_HOME"')


@pytest.fixture
def box(tmp_path: Path, codex: Path) -> Iterator[Sandbox]:
    with Sandbox({"codex": codex}, base=tmp_path / "boxes") as made:
        yield made


def test_a_run_sees_only_the_sandbox(
    tmp_path: Path, codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of the caller's environment arrives, a real `claude` first on
    the caller's PATH included, and the folder is gone afterwards."""
    _program(tmp_path / "callers" / "claude", "echo the real one")
    monkeypatch.setenv("PATH", f"{tmp_path / 'callers'}:{os.environ['PATH']}")
    monkeypatch.setenv("FLIGHTDECK_SERVER", "http://localhost:4000")
    with Sandbox({"codex": codex}, base=tmp_path / "boxes", home_name="a home") as made:
        out = made.run(["codex"], timeout=TIMEOUT_SECS).stdout
        assert out == f"home={made.root}/a home codex={made.root}/a home/.codex\n"
        shown = made.run(["env"], timeout=TIMEOUT_SECS).stdout
        assert "FLIGHTDECK_SERVER" not in shown
        assert f"PATH={made.bin}:/usr/bin:/bin\n" in shown
        assert "TZ=UTC\n" in shown
        claude = made.run(["sh", "-c", "command -v claude"], timeout=TIMEOUT_SECS)
        assert claude.stdout.strip() == str(made.bin / "claude")
        version = made.run(["claude", "--version"], timeout=TIMEOUT_SECS)
        assert version.returncode == 0 and "the real one" not in version.stdout
        root = made.root
    assert not root.exists()


# Prints each AGENTS.md from the nearest folder with a .git down to the
# working directory, as Codex reads them; without a .git, only the working
# directory's.
READ_INSTRUCTIONS = """
root=$PWD
while [ ! -e "$root/.git" ] && [ "$root" != / ]; do root=$(dirname "$root"); done
[ -e "$root/.git" ] || root=$PWD
folder=$PWD
while :; do
  [ ! -f "$folder/AGENTS.md" ] || cat "$folder/AGENTS.md"
  [ "$folder" != "$root" ] || break
  folder=$(dirname "$folder")
done
"""


def test_the_caller_s_instructions_and_repository_are_out_of_reach(
    tmp_path: Path,
) -> None:
    """The sandbox is below the caller's home, which may be a repository
    with instructions for agents in it. Neither an agent that starts at its
    project's root nor git finds that repository, in any folder a run may
    start in."""
    home = tmp_path / "callers-home"
    home.mkdir()
    subprocess.run(["git", "init", "-q", str(home)], check=True, timeout=TIMEOUT_SECS)
    (home / "AGENTS.md").write_text("the caller's own instructions\n")
    reader = _program(tmp_path / "tools" / "codex", READ_INSTRUCTIONS)
    with Sandbox({"codex": reader}, base=home / ".cache" / "boxes") as made:
        (made.work / "AGENTS.md").write_text("the run's\n")
        below = made.work / "below"
        below.mkdir()
        for cwd, seen in ((made.work, "the run's\n"), (below, "the run's\n")):
            assert made.run(["codex"], timeout=TIMEOUT_SECS, cwd=cwd).stdout == seen
        assert made.run(["codex"], timeout=TIMEOUT_SECS, cwd=made.home).stdout == ""
        # The working directory is a root itself, not only the folder above.
        (made.root / "AGENTS.md").write_text("beside the project\n")
        assert made.run(["codex"], timeout=TIMEOUT_SECS).stdout == "the run's\n"
        ask = ["git", "rev-parse", "--show-toplevel"]
        for cwd in (made.work, below, made.home, made.root):
            asked = made.run(ask, timeout=TIMEOUT_SECS, cwd=cwd)
            assert (asked.returncode, asked.stdout) == (128, "")
        # A run that needs a repository of its own can still make one.
        made.run(["git", "init", "-q"], timeout=TIMEOUT_SECS)
        own = made.run(ask, timeout=TIMEOUT_SECS, cwd=below)
        assert own.stdout.strip() == str(made.work)


def test_a_claude_that_is_not_the_stand_in_stops_every_run(
    box: Sandbox, tmp_path: Path
) -> None:
    other = _program(tmp_path / "other-claude", "echo the real one")
    stand_in = box.bin / "claude"
    for replace in (
        lambda: shutil.copy(other, stand_in),
        lambda: stand_in.symlink_to(other),
        lambda: None,
    ):
        stand_in.unlink(missing_ok=True)
        replace()
        with pytest.raises(SandboxRefused, match="not the stand-in"):
            box.run(["codex"], timeout=TIMEOUT_SECS)


def test_path_cannot_be_extended(box: Sandbox) -> None:
    with pytest.raises(SandboxRefused, match="PATH"):
        box.run(
            ["codex"],
            timeout=TIMEOUT_SECS,
            env={"PATH": f"{box.env['PATH']}:/opt/tools"},
        )


def test_the_real_claude_code_is_refused_by_its_name_and_install_paths(
    tmp_path: Path,
) -> None:
    installed = _program(tmp_path / "claude" / "versions" / "2.1.358")
    package = _program(tmp_path / "@anthropic-ai" / "claude-code" / "cli.js")
    link = tmp_path / "codex"
    for program in (installed, package):
        link.unlink(missing_ok=True)
        link.symlink_to(program)
        with pytest.raises(SandboxRefused, match="Claude Code"):
            Sandbox({"codex": link}, base=tmp_path / "boxes")
    with Sandbox(base=tmp_path / "boxes") as made:
        with pytest.raises(SandboxRefused, match="Claude Code"):
            made.run([installed], timeout=TIMEOUT_SECS)
    # A refused sandbox leaves nothing behind.
    assert list((tmp_path / "boxes").iterdir()) == []


def test_claude_code_as_an_argument_is_refused(box: Sandbox, tmp_path: Path) -> None:
    """`node <cli.js>` starts it as well: by its path, relative to the
    working directory, through a link, without the `.js` that node adds, as
    a flag's value, or as the package's folder."""
    package = _program(tmp_path / "@anthropic-ai" / "claude-code" / "cli.js")
    link = box.work / "agent.js"
    link.symlink_to(package)
    renamed = _program(tmp_path / "elsewhere" / "claude")
    for argument in (
        package,
        "agent.js",
        package.parent,
        renamed,
        package.with_suffix(""),
        "agent",
        f"--require={package}",
        "--import=./agent",
    ):
        with pytest.raises(SandboxRefused, match="Claude Code"):
            box.run(["sh", argument], timeout=TIMEOUT_SECS)
    # The stand-in, a folder that is only named so, the agent's id, and a
    # prompt longer than any file name are no Claude Code.
    (box.work / "claude").mkdir()
    for argument in (
        box.bin / "claude",
        "claude",
        "claude-code",
        "--agent=claude",
        "claude " * 1000,
        "--prompt=" + "claude " * 1000,
    ):
        assert box.run(["codex", argument], timeout=TIMEOUT_SECS).returncode == 0


def test_an_agent_in_the_caller_s_home_is_used_only_by_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "callers-home"
    program = _program(home / ".local" / "bin" / "codex")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{program.parent}:/usr/bin:/bin")
    with pytest.raises(SandboxRefused, match="in your home"):
        Sandbox({"codex": None}, base=tmp_path / "boxes")
    # Reached through a link outside the home, it still is in it.
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "codex").symlink_to(program)
    monkeypatch.setenv("PATH", f"{linked}:/usr/bin:/bin")
    with pytest.raises(SandboxRefused, match="in your home"):
        Sandbox({"codex": None}, base=tmp_path / "boxes")
    with Sandbox({"codex": program}, base=tmp_path / "boxes") as made:
        assert made.run(["codex"], timeout=TIMEOUT_SECS).returncode == 0


def test_a_windows_program_is_refused(tmp_path: Path) -> None:
    program = tmp_path / "codex"
    program.write_bytes(b"MZ\x90\x00")
    program.chmod(0o755)
    with pytest.raises(SandboxRefused, match="Windows"):
        Sandbox({"codex": program}, base=tmp_path / "boxes")


def test_an_agent_on_a_windows_drive_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A script there has nothing a Windows executable is known by. It is
    refused by its path, through a link to the drive, and through a link on
    the drive."""
    assert sandbox.WINDOWS_DRIVES == Path("/mnt")
    drives = tmp_path.resolve() / "mnt"
    monkeypatch.setattr(sandbox, "WINDOWS_DRIVES", drives)
    shim = _program(drives / "c" / "npm" / "codex")
    link = tmp_path / "codex"
    link.symlink_to(shim)
    elsewhere = _program(tmp_path / "tools" / "codex")
    link_on_drive = drives / "c" / "codex"
    link_on_drive.symlink_to(elsewhere)
    for program in (shim, link, link_on_drive):
        with pytest.raises(SandboxRefused, match="on a Windows drive"):
            Sandbox({"codex": program}, base=tmp_path / "boxes")
    with Sandbox({"codex": elsewhere}, base=tmp_path / "boxes") as made:
        assert made.run(["codex"], timeout=TIMEOUT_SECS).returncode == 0


def test_a_folder_outside_the_sandbox_is_refused(
    tmp_path: Path, codex: Path, box: Sandbox
) -> None:
    for name in ("../elsewhere", str(tmp_path / "elsewhere")):
        with pytest.raises(SandboxRefused, match="outside"):
            Sandbox({"codex": codex}, base=tmp_path / "boxes", home_name=name)
    for variable in ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME"):
        with pytest.raises(SandboxRefused, match=variable):
            box.run(["codex"], timeout=TIMEOUT_SECS, env={variable: str(tmp_path)})
    with pytest.raises(SandboxRefused, match="working directory"):
        box.run(["codex"], timeout=TIMEOUT_SECS, cwd=tmp_path)


def test_port_4000_is_refused_wherever_it_is_named(box: Sandbox) -> None:
    address = "http://localhost:4000/ingest/v1/logs"
    with pytest.raises(SandboxRefused, match="variable FLIGHTDECK_SERVER"):
        box.run(["codex"], timeout=TIMEOUT_SECS, env={"FLIGHTDECK_SERVER": address})
    for argument in (address, "--server=http://[::1]:4000", "127.0.0.1:4000"):
        with pytest.raises(SandboxRefused, match="an argument"):
            box.run(["codex", argument], timeout=TIMEOUT_SECS)
    box.write_config("codex", f'[otel]\nendpoint = "{address}"\n')
    with pytest.raises(SandboxRefused, match="config.toml"):
        box.run(["codex"], timeout=TIMEOUT_SECS)
    # Another port that starts with the same digits, and a plain number.
    box.write_config("codex", '[otel]\nendpoint = "http://localhost:40001"\n')
    (box.home / "models.json").write_text('{"limit":4000}')
    assert box.run(["codex"], timeout=TIMEOUT_SECS).returncode == 0


def test_connect_must_name_its_server(box: Sandbox, tmp_path: Path) -> None:
    """Without --server or --port, connect may fall back to port 4000. The
    listing and a removal choose no server."""
    flightdeck = _program(tmp_path / "flightdeck")
    server = ["--server", "http://localhost:4490"]
    for refused in (["codex"], ["codex", "--dry-run"], ["--all"]):
        with pytest.raises(SandboxRefused, match="--server"):
            box.run([flightdeck, "connect", *refused], timeout=TIMEOUT_SECS)
        for named in (server, ["--port", "4490"], ["--port=4490"]):
            box.run([flightdeck, "connect", *refused, *named], timeout=TIMEOUT_SECS)
        for real in (["--port", "4000"], ["--port=4000"], ["-port", " 04000"]):
            with pytest.raises(SandboxRefused, match="names port 4000"):
                box.run([flightdeck, "connect", *refused, *real], timeout=TIMEOUT_SECS)
    for allowed in ([], ["codex", "--remove"]):
        box.run([flightdeck, "connect", *allowed], timeout=TIMEOUT_SECS)


def test_a_credential_in_an_argument_is_refused(
    box: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In an argument every process of the machine can read it. As a
    variable of the one run it is passed on, and the refusal is silent
    about its value."""
    secret = "probe-" + "q7" * 15
    monkeypatch.setenv("FD_SANDBOX_PROBE_API_KEY", secret)
    with pytest.raises(SandboxRefused) as refused:
        box.run(["codex", f"key={secret}"], timeout=TIMEOUT_SECS)
    assert secret not in str(refused.value)
    show = ["sh", "-c", 'test -n "$CODEX_API_KEY"']
    run = box.run(show, timeout=TIMEOUT_SECS, env={"CODEX_API_KEY": secret})
    assert run.returncode == 0
    assert box.run(show, timeout=TIMEOUT_SECS).returncode == 1


def test_updates_and_vendor_telemetry_are_off(box: Sandbox) -> None:
    settings = box.home / ".codex" / "config.toml"
    for text in (
        settings.read_text(),
        box.write_config("codex", "a = 1\n").read_text(),
    ):
        assert "check_for_update_on_startup = false" in text
        assert "analytics.enabled = false" in text


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A process whose parent never reads its status stays as a zombie.
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_a_run_ends_with_everything_it_started(box: Sandbox, tmp_path: Path) -> None:
    """At its time limit, when ``until`` says so, and when the program ends
    before a child it left behind."""
    child = box.work / "child.pid"
    start = "sleep 600 & echo $! > child.pid; echo started"
    with pytest.raises(subprocess.TimeoutExpired):
        box.run(["sh", "-c", f"{start}; wait"], timeout=1.0)
    assert not _alive(int(child.read_text()))

    child.unlink()
    stopped = box.run(
        ["sh", "-c", f"{start}; wait"],
        timeout=TIMEOUT_SECS,
        until=lambda: child.exists() and bool(child.read_text()),
    )
    assert stopped.stopped
    assert not _alive(int(child.read_text()))

    ended = box.run(["sh", "-c", start], timeout=TIMEOUT_SECS)
    assert (ended.returncode, ended.stdout, ended.stopped) == (0, "started\n", False)
    assert not _alive(int(child.read_text()))


# -- the stub model ------------------------------------------------------------


def _post(url: str, body: dict[str, Any]) -> tuple[int, str]:
    request = urllib.request.Request(url, data=json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECS) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def _events(text: str) -> list[dict[str, Any]]:
    return [json.loads(n[6:]) for n in text.splitlines() if n.startswith("data: ")]


def test_the_stub_model_follows_its_script() -> None:
    """One reply per model request, the last one repeated; each stream
    names the call it asks for or the failure, and other routes do not use
    a reply up."""
    with stub_model.StubModel(
        stub_model.function_call("exec_command", {"cmd": "ls"}),
        stub_model.failed("no luck"),
        stub_model.http_error(500, "down"),
        stub_model.message("ok"),
    ) as model:
        url = f"{model.base_url}/responses"
        assert _post(f"{model.base_url}/turn-costs", {})[0] == 404
        call = _events(_post(url, {"model": "m"})[1])
        assert call[1]["item"]["name"] == "exec_command"
        assert json.loads(call[1]["item"]["arguments"]) == {"cmd": "ls"}
        assert call[2]["response"]["usage"] == stub_model.USAGE
        assert _events(_post(url, {})[1])[-1]["type"] == "response.failed"
        assert _post(url, {})[0] == 500
        ids = set()
        for _ in range(2):
            done = _events(_post(url, {})[1])[-1]["response"]
            assert done["output"][0]["content"][0]["text"] == "ok"
            ids.add(done["id"])
        assert len(ids) == 2
        assert len(model.model_requests) == 5
        assert model.model_requests[0] == {"model": "m"}


def test_a_reply_of_the_stub_model_can_depend_on_the_request() -> None:
    reply = stub_model.FromRequest(lambda body: stub_model.message(body["say"]))
    with stub_model.StubModel(reply, stub_model.message("ok")) as model:
        for text in ("one", "ok"):
            answer = _post(f"{model.base_url}/responses", {"say": "one"})[1]
            done = _events(answer)[-1]["response"]
            assert done["output"][0]["content"][0]["text"] == text


def test_the_stub_model_refuses_a_websocket_with_426() -> None:
    with stub_model.StubModel(stub_model.message("ok")) as model:
        request = urllib.request.Request(
            f"{model.base_url}/responses",
            headers={"Upgrade": "websocket", "Connection": "Upgrade"},
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=TIMEOUT_SECS)
        assert refused.value.code == 426
        assert (model.upgrades, model.model_requests) == (1, [])


def test_the_stub_model_speaks_chat_completions() -> None:
    """Text in parts, two calls side by side, the finish reason and the
    counts under that API's names; a request without tools takes ``aside``
    and leaves the script alone."""
    with stub_model.StubModel(
        stub_model.chat_calls(("read", {"path": "a"}), ("read", {"path": "b"})),
        stub_model.chat_message("be", "ta", more_input=1000),
        aside=stub_model.chat_message("A title"),
    ) as model:
        url = f"{model.base_url}/chat/completions"

        def ask(body: dict[str, Any]) -> list[dict[str, Any]]:
            text = _post(url, body)[1]
            assert text.endswith("data: [DONE]\n\n")
            return _events(text.removesuffix("data: [DONE]\n\n"))

        def words(chunks: list[dict[str, Any]]) -> str:
            choices = [c for chunk in chunks for c in chunk["choices"]]
            return "".join(c["delta"].get("content", "") for c in choices)

        tools = {"tools": [{"type": "function"}]}
        assert words(ask({"messages": []})) == "A title"
        calls = ask(tools)
        assert words(ask({"tools": []})) == "A title"
        asked = [c["choices"][0]["delta"]["tool_calls"][0] for c in calls[:2]]
        assert [c["index"] for c in asked] == [0, 1]
        assert len({c["id"] for c in asked}) == 2
        assert json.loads(asked[1]["function"]["arguments"]) == {"path": "b"}
        assert calls[2]["choices"][0]["finish_reason"] == "tool_calls"
        assert calls[3]["usage"] == stub_model.CHAT_USAGE
        answer = ask(tools)
        assert words(answer) == "beta"
        assert answer[2]["choices"][0]["finish_reason"] == "stop"
        assert answer[3]["usage"]["prompt_tokens"] == 1100
        assert answer[3]["usage"]["total_tokens"] == 1107
        assert (len(model.model_requests), len(model.aside_requests)) == (2, 2)


def test_the_stub_model_speaks_gemini_s_api() -> None:
    """Streamed and not, calls side by side, the counts, and an error with
    its name for the status."""
    with stub_model.StubModel(
        stub_model.gemini_error(503, "UNAVAILABLE", "busy"),
        stub_model.gemini_calls(("read", {"path": "a"}), ("read", {"path": "b"})),
        stub_model.gemini_message("ok"),
    ) as model:
        url = f"{model.root_url}/v1beta/models/tiny"
        status, text = _post(f"{url}:streamGenerateContent?alt=sse", {})
        assert (status, json.loads(text)["error"]["status"]) == (503, "UNAVAILABLE")
        [calls] = _events(_post(f"{url}:streamGenerateContent?alt=sse", {})[1])
        parts = calls["candidates"][0]["content"]["parts"]
        assert [p["functionCall"]["args"]["path"] for p in parts] == ["a", "b"]
        counts = dict(calls["usageMetadata"])
        assert counts.pop("totalTokenCount") == sum(counts.values()) - counts.pop(
            "cachedContentTokenCount"
        )
        whole = json.loads(_post(f"{url}:generateContent", {})[1])
        assert whole["candidates"][0]["content"]["parts"] == [{"text": "ok"}]
        assert whole["usageMetadata"] == stub_model.GEMINI_USAGE
        assert _post(f"{url}:countTokens", {})[0] == 404
        assert len(model.model_requests) == 3


def test_an_agent_and_its_sub_agents_have_scripts_of_their_own() -> None:
    """Told apart by what the user said before the first answer, wherever a
    text of the agent's own stands; the rest take the common script."""
    with stub_model.StubModel(
        stub_model.chat_message("common"),
        agents={
            "inner task": (stub_model.chat_message("inner"),),
            "main prompt": (
                stub_model.chat_message("first"),
                stub_model.chat_message("second"),
                stub_model.chat_message("third"),
            ),
        },
    ) as model:

        def ask(*said: tuple[str, str]) -> tuple[str, str]:
            messages = [{"role": role, "content": text} for role, text in said]
            chunks = _events(
                _post(f"{model.base_url}/chat/completions", {"messages": messages})[
                    1
                ].removesuffix("data: [DONE]\n\n")
            )
            return chunks[0]["choices"][0]["delta"]["content"], chunks[0]["id"]

        main = ("user", "a reminder"), ("user", "the main prompt")
        later = (*main, ("assistant", "first"), ("user", "about the inner task"))
        answers = [ask(*main), ask(("user", "inner task")), ask(*later), ask(*later)]
        answers.append(ask(("user", "something else")))
        assert [a for a, _ in answers] == [
            "first",
            "inner",
            "second",
            "third",
            "common",
        ]
        assert len({i for _, i in answers}) == len(model.model_requests) == 5

    with stub_model.StubModel(agents={"x": (stub_model.chat_message("x"),)}) as model:
        assert _post(f"{model.base_url}/chat/completions", {})[0] == 400


def test_a_held_answer_stops_after_its_first_part() -> None:
    waited = threading.Event()

    class Gate(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waited.set()
            return super().wait(timeout)

    gate = Gate()
    with stub_model.StubModel(
        stub_model.chat_message("one", "two", held=gate)
    ) as model:
        request = urllib.request.Request(
            f"{model.base_url}/chat/completions", data=b"{}"
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECS) as response:
            assert b"one" in response.readline()
            assert waited.wait(TIMEOUT_SECS)
            gate.set()
            assert b"two" in response.read()


# -- the hook recorder ---------------------------------------------------------


def _hook(
    folder: Path, payload: bytes, *options: str
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(Path(record_hook.__file__)), str(folder), *options],
        input=payload,
        capture_output=True,
        timeout=TIMEOUT_SECS,
    )


def test_the_hook_recorder_keeps_payloads_in_order_and_answers(tmp_path: Path) -> None:
    deny = {"decision": "block"}
    rule = {"event": "PreToolUse", "contains": '"two"', "answer": deny}
    (tmp_path / record_hook.ANSWERS).write_text(json.dumps([rule]))
    payloads = [
        b'{"hook_event_name":"SessionStart"}',
        b'{"hook_event_name":"PreToolUse","text":"one"}',
        b'{"hook_event_name":"PreToolUse","text":"two"}',
        b'{"hook_event_name":"PostToolUse","text":"two"}',
    ]
    answers = []
    for payload in payloads:
        ran = _hook(tmp_path, payload)
        assert (ran.returncode, ran.stderr) == (0, b"")
        answers.append(json.loads(ran.stdout) if ran.stdout else None)
    assert answers == [None, None, deny, None]
    assert [h["body"] for h in record_hook.read_hooks(tmp_path)] == payloads


def test_an_answer_of_the_hook_recorder_can_last(tmp_path: Path) -> None:
    """A stop given to one hook is the answer to the events it names from
    then on, and to no other."""
    stop = {"continue": False}
    rule = {"event": "BeforeTool", "contains": '"two"', "answer": stop}
    rule["then"] = ["BeforeModel", "BeforeTool"]
    (tmp_path / record_hook.ANSWERS).write_text(json.dumps([rule]))
    answers = []
    for event, text in (
        ("BeforeModel", "one"),
        ("BeforeTool", "one"),
        ("BeforeTool", "two"),
        ("BeforeModel", "three"),
        ("BeforeModel", "four"),
        ("SessionEnd", "two"),
    ):
        payload = {"hook_event_name": event, "text": text}
        ran = _hook(tmp_path, json.dumps(payload).encode())
        answers.append(json.loads(ran.stdout) if ran.stdout else None)
    assert answers == [None, None, stop, stop, stop, None]
    assert len(record_hook.read_hooks(tmp_path)) == len(answers)


def test_the_hook_recorder_never_disturbs_the_agent(tmp_path: Path) -> None:
    """Input that is not JSON, and a folder that is not there."""
    for folder, payload in ((tmp_path, b"not json"), (tmp_path / "gone", b"{}")):
        ran = _hook(folder, payload)
        assert (ran.returncode, ran.stdout, ran.stderr) == (0, b"", b"")


def test_the_hook_recorder_says_what_was_in_the_agent_s_log(tmp_path: Path) -> None:
    """For an agent whose payload does not name its event, and that writes a
    log late: the lines at the start, and how long the call took to come."""
    logs, hooks = tmp_path / "logs", tmp_path / "hooks"
    (logs / "s1").mkdir(parents=True)
    hooks.mkdir()
    log = logs / "s1" / "events.jsonl"
    log.write_text('{"id": 1}\n{"id": 2}\n{"half')
    options = ("--event", "preToolUse", "--watch", str(logs))
    payload = b'{"call": "call_7"}'
    assert _hook(hooks, payload, *options).returncode == 0

    log.write_text('{"id": 1}\n{"id": 2}\n{"call": "call_7"}\n')
    assert _hook(hooks, payload, *options, "--until", "call").returncode == 0
    missing = _hook(hooks, b'{"call": "call_8"}', *options, "--until", "call")
    assert missing.returncode == 0
    assert _hook(hooks, b"{}", *options, "--until", "call").returncode == 0

    first, second, third, without = record_hook.read_hooks(hooks)
    assert first == {
        "event": "preToolUse",
        "started_unix_nano": first["started_unix_nano"],
        "body": payload,
        "watched": {"lines": {"s1/events.jsonl": 2}},
    }
    assert 0 <= second["watched"]["waited_secs"] < 2
    assert third["watched"]["waited_secs"] is None
    assert without["body"] == b"{}"
    assert without["watched"] == {"lines": {"s1/events.jsonl": 3}}


def test_the_hook_recorder_waits_for_a_call_that_comes_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "events.jsonl"
    log.write_text("")

    def written(seconds: float) -> None:
        log.write_text("call_7\n")

    monkeypatch.setattr(record_hook.time, "sleep", written)
    assert record_hook._wait_for(tmp_path, "call_7") is not None


def test_the_hook_recorder_can_fail_when_told_to(tmp_path: Path) -> None:
    rule = {"event": "preToolUse", "contains": "", "answer": None, "exit": 3}
    (tmp_path / record_hook.ANSWERS).write_text(json.dumps([rule]))
    ran = _hook(tmp_path, b"{}", "--event", "preToolUse")
    assert (ran.returncode, ran.stdout, ran.stderr) == (3, b"", b"")
    assert _hook(tmp_path, b"{}", "--event", "agentStop").returncode == 0
    # A wrong command line is no refusal either.
    assert _hook(tmp_path, b"{}", "--event").returncode == 0


def test_the_probe_says_what_a_hook_can_do(tmp_path: Path) -> None:
    """Once with everything there and once with nothing, and its process
    writes on after the hook has ended."""
    home, copilot = tmp_path / "home", tmp_path / "copilot"
    (home / "data").mkdir(parents=True)
    (home / "data" / "file").write_text("")
    (home / "program").write_text("#!/bin/sh\nexit 0\n")
    (home / "program").chmod(0o755)
    (copilot / "session-state").mkdir(parents=True)

    def probe(folder: str, home: Path, copilot: Path, address: str) -> dict[str, bool]:
        out = tmp_path / folder
        out.mkdir()
        program = str(Path(record_hook.__file__).with_name("probe_hook.py"))
        hook = subprocess.Popen(
            [sys.executable, program, str(out), str(home), address],
            env={**os.environ, "COPILOT_HOME": str(copilot)},
            start_new_session=True,
        )
        assert hook.wait(TIMEOUT_SECS) == 0
        # What an agent does that ends the children of its hooks.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(hook.pid, signal.SIGKILL)
        reach: dict[str, bool] = json.loads((out / "reach.json").read_text())
        return reach

    with stub_model.StubModel(stub_model.message("ok")) as model:
        address = f"{model.base_url}/models"
        assert set(probe("all", home, copilot, address).values()) == {True}
    gone = tmp_path / "gone"
    # The server above has stopped listening.
    assert set(probe("none", gone, gone, address).values()) == {False}
    beats = tmp_path / "all" / "beats"

    def written() -> int:
        return beats.read_text().count("\n") if beats.exists() else 0

    before, deadline = written(), time.monotonic() + TIMEOUT_SECS
    while written() <= before:
        assert time.monotonic() < deadline, "the detached process does not write"
        time.sleep(0.02)
