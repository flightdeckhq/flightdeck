"""Static checks on the playground scripts.

They call real providers, so CI never runs them; what can be checked
without a run is that none of them writes to a stack other than the one
the environment names, and how their runner treats one that hangs.
"""

from __future__ import annotations

import ast
import importlib.util
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_PLAYGROUND = Path(__file__).resolve().parents[3] / "playground"
# The one module that reads the server's address and token.
_HELPERS = "_helpers.py"
_ADDRESS_VARIABLES = frozenset({"FLIGHTDECK_SERVER", "FLIGHTDECK_API_URL", "FLIGHTDECK_TOKEN"})
# The development stack's address and token, as a script would hard-code them.
_DEV_STACK_LITERALS = ("localhost:4000", "127.0.0.1:4000", "tok_dev")

_SCRIPTS = sorted(p for p in _PLAYGROUND.glob("*.py") if p.name != _HELPERS)


def _docstrings(tree: ast.Module) -> set[int]:
    """The ids of the tree's docstring nodes, which may name an address."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def _environment_reads(tree: ast.Module) -> set[str]:
    """The names read as ``os.environ[...]``, ``os.environ.get(...)`` or
    ``os.getenv(...)``; setting or popping a variable is not a read."""
    names: set[str] = set()
    for node in ast.walk(tree):
        key: ast.expr | None = None
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            if ast.unparse(node.value) == "os.environ":
                key = node.slice
        elif (
            isinstance(node, ast.Call)
            and node.args
            and ast.unparse(node.func) in {"os.environ.get", "os.getenv"}
        ):
            key = node.args[0]
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            names.add(key.value)
    return names


def _own_addresses(source: str) -> list[str]:
    """What in a script's source names a stack without the helper."""
    tree = ast.parse(source)
    docstrings = _docstrings(tree)
    literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and any(literal in node.value for literal in _DEV_STACK_LITERALS)
    ]
    return literals + sorted(_environment_reads(tree) & _ADDRESS_VARIABLES)


@pytest.mark.skipif(not _SCRIPTS, reason="no playground in this checkout")
@pytest.mark.parametrize("script", _SCRIPTS, ids=lambda p: p.name)
def test_a_playground_script_takes_the_stack_from_the_helper(script: Path) -> None:
    """A script with its own default address writes to the stack on port
    4000 when the run was pointed elsewhere."""
    assert _own_addresses(script.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ('API = os.environ.get("FLIGHTDECK_API_URL", "http://localhost:4000/api")', 2),
        ('init(server="http://localhost:4000/ingest", token="tok_dev")', 2),
        ('T = os.environ["FLIGHTDECK_TOKEN"]', 1),
        ('H = {"Authorization": f"Bearer {os.getenv(\'FLIGHTDECK_TOKEN\')}"}', 1),
        ('"""Runs against localhost:4000."""\nos.environ.pop("FLIGHTDECK_API_URL", None)', 0),
    ],
)
def test_the_check_finds_a_script_that_names_its_own_stack(source: str, found: int) -> None:
    assert len(_own_addresses(source)) == found


@pytest.mark.skipif(not _SCRIPTS, reason="no playground in this checkout")
@pytest.mark.skipif(sys.version_info >= (3, 14), reason="run_all.py refuses this Python")
def test_the_runner_shows_what_a_killed_script_had_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """Script 28, which gets the long limit, hangs after its first check:
    its output is a file here, as in a log, where Python holds it back."""
    shutil.copy(_PLAYGROUND / "run_all.py", tmp_path)
    printed = tmp_path / "printed"
    (tmp_path / "28_claude_agent_sdk.py").write_text(
        "import time\nfrom pathlib import Path\n"
        "print('PASS the first check')\nPath('printed').touch()\n"
        "while True:\n    time.sleep(1)\n"
    )

    def killed_at_its_limit(command: list[Any], *, timeout: float, **kwargs: Any) -> int:
        with subprocess.Popen(command, **kwargs) as script:
            try:
                while not printed.exists():
                    assert script.poll() is None
                    time.sleep(0.01)
            finally:
                script.kill()
        raise subprocess.TimeoutExpired(command, timeout)

    spec = importlib.util.spec_from_file_location("playground_run_all", tmp_path / "run_all.py")
    assert spec is not None and spec.loader is not None
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(subprocess, "call", killed_at_its_limit)
    assert runner.main() == 1
    out = capfd.readouterr().out
    assert "PASS the first check" in out
    assert f"timeout after {runner.LONG_TIMEOUT_S}s" in out
