"""The suite reports only to the stack under test: ``conftest.py`` removes
the ``FLIGHTDECK_*`` variables of the developer's shell, which would win
over the server a test passes to the sensor, and keeps the
``FLIGHTDECK_TEST_*`` and ``FLIGHTDECK_DEV_*`` ones that describe the
stack."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
# Importing the conftest takes about a second; past this it has hung.
_IMPORT_TIMEOUT_SECS = 60.0

_CODE = """
import json, os
import tests.integration.conftest
print(json.dumps({k: v for k, v in os.environ.items() if k.startswith("FLIGHTDECK_")}))
"""


def test_only_the_settings_of_the_stack_under_test_survive() -> None:
    settings = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(("FLIGHTDECK_TEST_", "FLIGHTDECK_DEV_"))
    }
    run = subprocess.run(
        [sys.executable, "-c", _CODE],
        cwd=_REPO_ROOT,
        env={
            **os.environ,
            "FLIGHTDECK_SERVER": "http://127.0.0.1:1",
            "FLIGHTDECK_API_URL": "http://127.0.0.1:1/api",
            "FLIGHTDECK_TOKEN": "made-up",
            "FLIGHTDECK_CAPTURE_TOOL_INPUTS": "true",
        },
        capture_output=True,
        text=True,
        timeout=_IMPORT_TIMEOUT_SECS,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.splitlines()[-1]) == settings
