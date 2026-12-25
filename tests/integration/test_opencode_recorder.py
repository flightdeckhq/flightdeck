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

pytest.importorskip("opentelemetry.proto")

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


def test_a_refused_sandbox_ends_the_recorder(tmp_path: Path) -> None:
    """The stub model is stopped too; a hang ends in TimeoutExpired."""
    out = tmp_path / "opencode-2.6.7" / "prompt"
    ran = _python(RECORD, "prompt", "2.6.7", str(tmp_path / "gone"), str(out))
    assert ran.returncode == 1
    assert "SandboxRefused: no such program" in ran.stderr


def _write(
    tmp_path: Path, data: dict[str, Any], **env: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "opencode-2.6.7" / "ok"
    records = [json.loads(_record("event", "x", **data))]
    ran = _python(WRITE, json.dumps(records), json.dumps(MANIFEST), str(out), **env)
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
