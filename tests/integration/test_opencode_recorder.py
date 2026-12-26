"""The recorder of OpenCode keeps only a recording that shows what its
scenario says and that holds nothing of the recording machine.

tests/agents/record_opencode.py, run here without OpenCode: a shell script
stands in for the program. The recordings themselves are checked by
test_otlp_fixtures.py and by plugin/tests/opencode_fixtures.test.mjs.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from . import _otlp_proto

_otlp_proto.require()

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "tests" / "agents"
# Long enough to start Python and a shell script on a loaded machine.
TIMEOUT_SECS = 60.0

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the sandbox runs on Linux and macOS"
)

# In a process of its own: ``agents`` is another package where the OpenAI
# Agents SDK is installed.
RECORD = """
import json, sys
from pathlib import Path
import record_opencode as r
name, version, program, out = sys.argv[1:]
scenario = next(s for s in r.SCENARIOS if s.name == name and version in s.versions)
print(json.dumps(r.record(scenario, Path(program), version, Path(out))))
"""
# What each scenario with a server says of a run that shows all of ``shows``
# and one too few of what the server was kept for.
UNREACHED = """
import json
import record_opencode as r
said = {}
for s in (s for s in r.SCENARIOS if s.serve_until):
    what, least = s.serve_until
    counts = {**s.shows, what: least - 1}
    seen = r.Seen(
        {"inst": i, "kind": k.split(" ")[0], "name": k.split(" ")[1], "data": {}}
        for k, n in counts.items() for i in range(n)
    )
    said[s.name] = [r._missing(s, seen), f"{least - 1} of {what!r}, not {least}"]
print(json.dumps(said))
"""
MAIN = """
import sys
from pathlib import Path
import record_opencode as r
program, fixtures = sys.argv[1:]
r.FIXTURES = Path(fixtures)
r.main(["--opencode", program, "prompt"])
"""
WRITE = """
import json, sys
from pathlib import Path
import record_opencode as r
records, manifest, out = json.loads(sys.argv[1]), json.loads(sys.argv[2]), Path(sys.argv[3])
r.write(records, out, manifest, lambda text: text.replace("/box/work", "/home/user/project"))
"""

MANIFEST = {
    "scenario": "ok",
    "agent": "opencode",
    "version": "2.6.7",
    "system": "Linux x86_64",
    "source": "recorded",
    "content": True,
    "commands": [["opencode", "run", "/box/work"]],
}


def _python(code: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    import os

    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=FOLDER,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECS,
    )


def _record(kind: str, name: str, **data: Any) -> str:
    return json.dumps(
        {"n": 0, "t": 1, "inst": 0, "kind": kind, "name": name, "data": data}
    )


def _opencode(path: Path, *lines: str, status: int = 0) -> Path:
    """A program that writes these records, as the plugin in it would."""
    body = "".join(f"printf '%s\\n' '{line}' >> \"$RECORDER_FILE\"\n" for line in lines)
    path.write_text(f"#!/bin/sh\n{body}exit {status}\n")
    path.chmod(0o755)
    return path


STARTED = _record("event", "session.step.ended", directory="here")
TITLED = _record("hook", "session.title")


def test_a_scenario_that_shows_what_it_should_is_written(tmp_path: Path) -> None:
    program = _opencode(tmp_path / "opencode", STARTED, TITLED)
    out = tmp_path / "opencode-2.6.7" / "prompt"
    ran = _python(RECORD, "prompt", "2.6.7", str(program), str(out))
    assert ran.returncode == 0, ran.stderr
    assert (out / "records.jsonl").read_text().count("\n") == 2
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["files"] == [{"file": "records.jsonl"}]
    assert manifest["commands"][0][:3] == ["opencode", "run", "--standalone"]
    # The stub's own port is not in the recording.
    assert "http://127.0.0.1:8080/v1" in json.dumps(manifest["config"])


@pytest.mark.parametrize(
    ("lines", "status", "says"),
    [
        ((STARTED,), 0, "0 of 'hook session.title', not 1"),
        ((), 0, "0 of 'event session.step.ended', not 1"),
        ((STARTED, TITLED), 3, "opencode ended with 3"),
    ],
)
def test_a_scenario_that_shows_something_else_is_not_written(
    tmp_path: Path, lines: tuple[str, ...], status: int, says: str
) -> None:
    program = _opencode(tmp_path / "opencode", *lines, status=status)
    out = tmp_path / "opencode-2.6.7" / "prompt"
    ran = _python(RECORD, "prompt", "2.6.7", str(program), str(out))
    assert ran.returncode == 1
    assert says in ran.stderr
    assert not out.exists()


def test_a_server_ended_before_its_record_came_is_not_written() -> None:
    ran = _python(UNREACHED)
    assert ran.returncode == 0, ran.stderr
    said = json.loads(ran.stdout)
    assert {"compaction-and-delete", "stop-in-compaction", "two-folders"} <= said.keys()
    for name, (says, expected) in said.items():
        assert says == expected, name


@pytest.mark.parametrize("shown", [True, False])
def test_a_recording_is_replaced_only_by_a_new_one(tmp_path: Path, shown: bool) -> None:
    program = _opencode(tmp_path / "opencode", STARTED, *([TITLED] if shown else []))
    script = program.read_text().replace(
        "#!/bin/sh\n", '#!/bin/sh\n[ "$1" = --version ] && echo 2.6.7 && exit\n'
    )
    program.write_text(script)
    out = tmp_path / "fixtures" / "agents" / "opencode-2.6.7" / "prompt"
    out.mkdir(parents=True)
    (out / "old").write_text("the recording there is")
    ran = _python(MAIN, str(program), str(tmp_path / "fixtures"))
    assert ran.returncode == (0 if shown else 1), ran.stderr
    names = sorted(p.name for p in out.iterdir())
    assert names == (["manifest.json", "records.jsonl"] if shown else ["old"])


def test_a_refused_sandbox_ends_the_recorder(tmp_path: Path) -> None:
    """The stub model is stopped too; a hang ends in TimeoutExpired."""
    out = tmp_path / "opencode-2.6.7" / "prompt"
    ran = _python(RECORD, "prompt", "2.6.7", str(tmp_path / "gone"), str(out))
    assert ran.returncode == 1
    assert "SandboxRefused: no such program" in ran.stderr


def _write(
    tmp_path: Path,
    data: dict[str, Any],
    kind: str = "event",
    name: str = "x",
    manifest: dict[str, Any] = MANIFEST,
    **env: str,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "opencode-2.6.7" / "ok"
    records = [json.loads(_record(kind, name, **data))]
    ran = _python(WRITE, json.dumps(records), json.dumps(manifest), str(out), **env)
    return ran, out


def test_paths_and_a_provider_s_blobs_are_replaced(tmp_path: Path) -> None:
    ran, out = _write(
        tmp_path,
        {"/box/work/a": "/box/work/b", "native": {"signature": "Ab1+" * 40}, "n": 7},
    )
    assert ran.returncode == 0, ran.stderr
    [record] = map(json.loads, (out / "records.jsonl").read_text().splitlines())
    assert record["data"] == {
        "/home/user/project/a": "/home/user/project/b",
        "native": {"signature": "[opaque]"},
        "n": 7,
    }
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["commands"] == [["opencode", "run", "/home/user/project"]]


def test_opencode_s_own_words_to_the_model_are_not_kept(tmp_path: Path) -> None:
    """Nor the history: what is left says which model gets how many texts, how
    long each is and which tools."""
    event = {
        "sessionID": "ses_1",
        "model": {"id": "tiny"},
        "system": [
            {"type": "text", "text": "You are an agent", "metadata": {"text": "Today"}},
            {"type": "text", "text": "Your model"},
        ],
        "messages": [{"role": "user", "content": "go"}],
        "tools": {"read": {"description": "Read a file"}},
    }
    ran, out = _write(tmp_path, {"event": event}, "hook", "session.context")
    assert ran.returncode == 0, ran.stderr
    [record] = map(json.loads, (out / "records.jsonl").read_text().splitlines())
    assert record["data"]["event"] == {
        "sessionID": "ses_1",
        "model": {"id": "tiny"},
        "system": [
            {"type": "text", "text": "[system prompt: 16 characters]"},
            {"type": "text", "text": "[system prompt: 10 characters]"},
        ],
        "messages": ["[dropped by the recorder]"],
        "tools": {"read": {}},
    }


def test_what_opencode_says_of_a_sub_agent_at_work_is_cut_to_its_id(
    tmp_path: Path,
) -> None:
    said = "The subagent is working in the background (sessionID: ses_1)."
    result = {"content": [{"text": f"{said} You will\nreceive a message"}]}
    ran, out = _write(tmp_path, result)
    assert ran.returncode == 0, ran.stderr
    [record] = map(json.loads, (out / "records.jsonl").read_text().splitlines())
    [part] = record["data"]["content"]
    assert part["text"] == f"{said} [tool output: 26 characters]"


@pytest.mark.parametrize("provider", ["stub model", "anthropic"])
def test_a_real_model_s_words_are_not_kept(tmp_path: Path, provider: str) -> None:
    """Of an answer, a title and what it asks a sub-agent only the length;
    what the scenario typed and the answer it asks for stay."""
    given = {
        "data": {"text": "A stub title", "input": {"prompt": "Reply with ok"}},
        "asked": "beta line two",
        "typed": "say it",
    }
    manifest = {**MANIFEST, "provider": provider, "commands": [["run", "say it"]]}
    ran, out = _write(tmp_path, given, name="session.text.ended", manifest=manifest)
    assert ran.returncode == 0, ran.stderr
    [record] = map(json.loads, (out / "records.jsonl").read_text().splitlines())
    if provider == "stub model":
        assert record["data"] == given
    else:
        assert record["data"] == {
            "data": {
                "text": "[model text: 12 characters]",
                "input": {"prompt": "[model text: 13 characters]"},
            },
            "asked": "beta line two",
            "typed": "[model text: 6 characters]",
        }


@pytest.mark.parametrize(
    "leak", ["/home/somebody/x", "somebody@example.org", "a-made-up-credential"]
)
def test_what_names_the_machine_or_a_credential_is_refused(
    tmp_path: Path, leak: str
) -> None:
    ran, out = _write(tmp_path, {"text": leak}, FAKE_API_KEY="a-made-up-credential")
    assert ran.returncode == 1
    assert "it fails the checks" in ran.stderr
    assert not out.exists()
