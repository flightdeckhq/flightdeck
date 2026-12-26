"""The Python versions the package declares are the ones CI tests.

pip offers no release on a Python outside ``requires-python``, and a
version inside it that no CI lane runs is a promise nobody checked."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_PROJECT = tomllib.loads((_REPO / "sensor" / "pyproject.toml").read_text())["project"]


def _declared() -> list[str]:
    """Every minor version ``requires-python`` admits, oldest first."""
    window = re.fullmatch(r">=3\.(\d+),<3\.(\d+)", _PROJECT["requires-python"])
    assert window is not None, _PROJECT["requires-python"]
    return [f"3.{minor}" for minor in range(int(window[1]), int(window[2]))]


def test_every_declared_python_has_its_classifier() -> None:
    prefix = "Programming Language :: Python :: 3."
    named = [c.rpartition(" ")[2] for c in _PROJECT["classifiers"] if c.startswith(prefix)]
    assert named == _declared()


def test_ci_runs_the_suite_on_every_declared_python() -> None:
    """In the lane with the framework packages, the workflow's ``sensor``
    job; the other lanes run a selection."""
    workflow = (_REPO / ".github" / "workflows" / "ci.yml").read_text()
    job = workflow.partition("\n  sensor:\n")[2]
    matrix = re.search(r"python-version: (\[.*\])", job)
    assert matrix is not None
    assert json.loads(matrix[1]) == _declared()
