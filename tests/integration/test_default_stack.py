"""A run that names no stack writes to the default address only when this
checkout started what serves there. Another checkout's stack on that
address may be the Flightdeck someone works with, so the suite and the
seed scripts must stop before their first request.

Each case runs from a temporary copy of the test tree whose own dev stack
is recorded on another address, while a listener stands on the default
one. The rule itself is tested in ``scripts/test-dev-stack.sh``."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
# A refusal takes a second or two; past this the child runs against
# something instead.
_CHILD_TIMEOUT_SECS = 120.0


class Listener:
    """Accepts connections on a free loopback port and records the port each
    came from, in the order they were made."""

    def __init__(self) -> None:
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._socket.getsockname()[1]
        self.peers: list[int] = []
        self.changed = threading.Condition()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, peer = self._socket.accept()
            except OSError:
                return
            conn.close()
            with self.changed:
                self.peers.append(peer[1])
                self.changed.notify_all()

    def close(self) -> None:
        # shutdown, not close alone: it wakes the blocked accept.
        self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()
        self._thread.join(timeout=5)


@pytest.fixture
def listener() -> Iterator[Listener]:
    server = Listener()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def other_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    shutil.copytree(
        _REPO_ROOT / "tests",
        root / "tests",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (root / "scripts").mkdir()
    shutil.copy2(_REPO_ROOT / "scripts" / "dev-stack.sh", root / "scripts")
    (root / ".dev").mkdir()
    (root / ".dev" / "stack.env").write_text(
        "FLIGHTDECK_DEV_MODE=sqlite\n"
        f"FLIGHTDECK_DEV_DATA_DIR={root}/data\n"
        "FLIGHTDECK_TEST_BASE_URL=http://localhost:1\n"
        f"FLIGHTDECK_TEST_SQLITE_DB={root}/data/flightdeck.db\n",
        encoding="utf-8",
    )
    return root


@pytest.mark.parametrize(
    "command",
    [
        [
            "-m",
            "pytest",
            "-p",
            "no:respx",
            "-p",
            "no:cacheprovider",
            "tests/integration/test_killswitch.py",
        ],
        ["tests/e2e-fixtures/seed.py"],
        ["tests/e2e-fixtures/seed_long_run.py", "needle", "1"],
    ],
    ids=["suite", "seed", "long-run-seed"],
)
def test_a_default_stack_of_another_checkout_receives_nothing(
    command: list[str], other_checkout: Path, listener: Listener
) -> None:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("FLIGHTDECK_", "PYTEST_"))
    }
    env["FLIGHTDECK_DEV_PORT"] = str(listener.port)
    run = subprocess.run(
        [sys.executable, *command],
        cwd=other_checkout,
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECS,
        check=False,
    )
    output = run.stdout + run.stderr
    assert run.returncode != 0, output
    assert f"http://localhost:{listener.port}, was not started from" in output
    assert "FLIGHTDECK_DEV_PROJECT, FLIGHTDECK_DEV_PORT" in output
    assert "FLIGHTDECK_TEST_BASE_URL" in output

    # Connections are accepted in order: once this one is recorded, any the
    # child made is recorded before it.
    with socket.create_connection(("127.0.0.1", listener.port), timeout=5) as own:
        own_port = own.getsockname()[1]
        with listener.changed:
            assert listener.changed.wait_for(
                lambda: own_port in listener.peers, timeout=5
            )
            assert listener.peers == [own_port]
