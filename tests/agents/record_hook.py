"""The hook a recording registers with an agent: it keeps what it was given.

    /usr/bin/python3 record_hook.py <folder> [<seconds>]

Writes stdin, unchanged, to ``<folder>/<unix nanoseconds>-<event>-<pid>.json``.
When ``<folder>/answers.json`` exists it is a list of
``{"event": ..., "contains": ..., "answer": {...}}``, and the first whose
event matches and whose text is in the payload is printed, so that a
recording can show a refusal. With ``"then": [<event>, ...]`` in it, that
answer is from then on the answer to those events too, as a stop's is.
Otherwise it prints nothing. With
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
# The rules a given answer left behind, first in line for the next hooks.
_LASTING = "lasting-answers.json"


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
    text = raw.decode("utf-8", errors="replace")
    for rule in [r for name in (_LASTING, ANSWERS) for r in _rules(folder / name)]:
        if rule["event"] == event and rule["contains"] in text:
            if then := rule.get("then"):
                left = [
                    {**rule, "event": e, "contains": "", "then": None} for e in then
                ]
                # Renamed into place too: another hook may be reading it.
                partial = folder / f"{_LASTING}.{os.getpid()}"
                partial.write_text(json.dumps(left))
                partial.rename(folder / _LASTING)
            print(json.dumps(rule["answer"]))
            break
    time.sleep(wait_secs)


def _rules(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text()) if path.exists() else []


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
