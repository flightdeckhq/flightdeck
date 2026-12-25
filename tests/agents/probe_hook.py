"""The hook a recording registers to find out what a hook may do.

    /usr/bin/python3 probe_hook.py <folder> <home> <address>

Writes ``reach.json`` to ``<folder>``: what it can use of the things a hook
of Flightdeck needs. Then it starts a process of its own, detached as far
as a program can be, which writes the time to ``beats`` ten times a second
for a few seconds and ends; whoever reads that file sees whether the
process outlived its hook and the agent.

``<home>`` holds ``data/file`` and ``program``, stand-ins for Flightdeck's
data folder and its binary in a user's home. ``<address>`` is something
that answers HTTP on the loopback interface. The agent's log folder comes
from ``COPILOT_HOME``. Standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

REACH = "reach.json"
BEATS = "beats"
# Longer than any scenario that registers this hook runs, and still soon over.
_BEATING_SECS = 10.0
_BEAT_SECS = 0.1
_ANSWER_SECS = 3.0


def _can(what: Callable[[], object]) -> bool:
    try:
        what()
    except Exception:  # noqa: BLE001 - whatever stops it, it cannot
        return False
    return True


def main(folder: Path, home: Path, address: str) -> None:
    reach = {
        "the session logs": _can(
            lambda: os.listdir(Path(os.environ["COPILOT_HOME"], "session-state"))
        ),
        "a data folder in the home": _can(
            lambda: (home / "data" / "file").write_text("written by the hook\n")
        ),
        "a program in the home": _can(
            lambda: subprocess.run([home / "program"], check=True)
        ),
        "a server on this machine": _can(
            lambda: urllib.request.urlopen(address, timeout=_ANSWER_SECS).close()
        ),
    }
    (folder / REACH).write_text(json.dumps(reach))
    subprocess.Popen(
        [sys.executable, __file__, "--beat", str(folder)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def beat(folder: Path) -> None:
    ends = time.monotonic() + _BEATING_SECS
    while time.monotonic() < ends:
        # Fails once the folder is deleted, which ends it too.
        with (folder / BEATS).open("a") as f:
            f.write(f"{time.time_ns()}\n")
        time.sleep(_BEAT_SECS)


if __name__ == "__main__":
    if sys.argv[1] == "--beat":
        beat(Path(sys.argv[2]))
    else:
        main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
