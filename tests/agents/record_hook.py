"""The hook a recording registers with an agent: it keeps what it was given.

    /usr/bin/python3 record_hook.py <folder> [<seconds>]

Writes stdin, unchanged, to ``<folder>/<unix nanoseconds>-<event>-<pid>.json``.
When ``<folder>/answers.json`` exists it is a list of
``{"event": ..., "contains": ..., "answer": {...}}``, and the first whose
event matches and whose text is in the payload is printed, so that a
recording can show a refusal. Otherwise it prints nothing. With
``<seconds>`` it then waits that long, for an agent that would otherwise end
before it sent its telemetry. It always exits 0 and never says anything on
stderr: some agents read that as a refusal.

``read_hooks`` reads the folder back. Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ANSWERS = "answers.json"


def main(folder: Path, wait_secs: float = 0.0) -> None:
    started = time.time_ns()
    raw = sys.stdin.buffer.read()
    payload = json.loads(raw)
    event = str(payload.get("hook_event_name") or "unknown")
    name = f"{started}-{event}-{os.getpid()}.json"
    # Renamed into place, so that a hook killed half way leaves no file a
    # reader would take for a payload.
    partial = folder / f"{name}.partial"
    partial.write_bytes(raw)
    partial.rename(folder / name)
    answers = folder / ANSWERS
    if answers.exists():
        text = raw.decode("utf-8", errors="replace")
        for rule in json.loads(answers.read_text()):
            if rule["event"] == event and rule["contains"] in text:
                print(json.dumps(rule["answer"]))
                break
    time.sleep(wait_secs)


def read_hooks(folder: Path) -> list[dict[str, Any]]:
    """The payloads a folder holds, in the order the hooks started: the
    event, when its hook started (unix nanoseconds) and the bytes it read."""
    hooks = []
    for path in folder.glob("[0-9]*-*.json"):
        started, event, _ = path.stem.split("-")
        hooks.append(
            {"event": event, "started_unix_nano": started, "body": path.read_bytes()}
        )
    return sorted(hooks, key=lambda h: int(h["started_unix_nano"]))


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), *(float(a) for a in sys.argv[2:3]))
    except Exception:  # noqa: BLE001 - a recorder never disturbs the agent
        pass
