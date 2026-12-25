"""The unit suite never reports to the developer's Flightdeck.

A shell that exports ``FLIGHTDECK_SERVER`` and ``FLIGHTDECK_TOKEN`` for
real work must be able to run the suite: ``tests/conftest.py`` removes the
variables before the sensor is imported, and the network guard refuses the
sensor's default server, ``localhost:4000``, which is what a test that
names no server would reach.
"""

from __future__ import annotations

import re
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from flightdeck_sensor.config import DEFAULT_SERVER
from tests import network_guard
from tests.unit._child_process import CHILD_TIMEOUT_SECS, CaptureServer, child_env, run_python

_SENSOR_ROOT = Path(__file__).resolve().parents[2]
# Tests that call init() with a server and a token and stub nothing: each
# reports its session to the environment's server when that is not removed.
_REPORTING_TESTS = "tests/unit/test_provider_enum.py"
# The inner run is a whole pytest process that imports the provider SDKs, so
# it gets longer than one child script: about fifteen seconds on an idle machine,
# several times that on a slow runner whose cores the parallel suite shares.
_INNER_RUN_TIMEOUT_SECS = 180.0


def test_a_run_with_the_developers_variables_set_reports_nothing_to_their_server() -> None:
    with CaptureServer() as developers:
        env = child_env(FLIGHTDECK_SERVER=developers.url, FLIGHTDECK_TOKEN="made-up")
        run = subprocess.run(
            [sys.executable, "-m", "pytest", _REPORTING_TESTS, "-q", "-p", "no:cacheprovider"],
            cwd=_SENSOR_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=_INNER_RUN_TIMEOUT_SECS,
            check=False,
        )
    assert run.returncode == 0, run.stdout + run.stderr
    assert re.search(r"\b[1-9]\d* passed\b", run.stdout), run.stdout
    assert developers.gets == []
    assert developers.events == []


def test_the_guarded_port_is_the_default_servers() -> None:
    assert urlsplit(DEFAULT_SERVER).port == network_guard.FLIGHTDECK_PORT


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_a_connection_to_the_default_server_is_refused(host: str) -> None:
    with pytest.raises(ConnectionRefusedError, match="may not connect to Flightdeck's port"):
        socket.create_connection((host, network_guard.FLIGHTDECK_PORT), timeout=5)


def test_a_child_that_reaches_for_the_default_server_fails_the_test_that_started_it() -> None:
    code = """
        import contextlib, socket
        with contextlib.suppress(OSError):
            socket.create_connection(("127.0.0.1", 4000), timeout=5)
    """
    with pytest.raises(AssertionError, match=re.escape("traffic '127.0.0.1'")):
        run_python(code, timeout=CHILD_TIMEOUT_SECS)
