"""The hook a recording registers with an agent: it keeps what it was given.

    /usr/bin/python3 record_hook.py <folder> [<seconds>]
        [--event <name>] [--watch <folder>] [--until <key>]

Writes stdin, unchanged, to ``<folder>/<unix nanoseconds>-<event>-<pid>.json``.
The event is the payload's ``hook_event_name``, or ``--event`` for an agent
whose payload does not say it.

When ``<folder>/answers.json`` exists it is a list of
``{"event": ..., "contains": ..., "answer": {...}}``, and the first whose
event matches and whose text is in the payload is printed, so that a
recording can show a refusal. With ``"then": [<event>, ...]`` in it, that
answer is from then on the answer to those events too, as a stop's is.
With ``"exit": <status>`` the hook ends with that status, for a hook that
fails; ``answer`` may be null then. Otherwise it prints nothing.

``--watch`` is a folder where the agent writes a log of its own: how many
lines each ``*.jsonl`` below it had when the hook started goes beside the
payload, so that a recording shows what a hook can read there. With
``--until`` the hook then waits until one of those files holds the
payload's value for that key, at most two seconds, and says how long it
took. It does not wait for a payload without that key.

With ``<seconds>`` it then waits that long, for an agent that would
otherwise end before it sent its telemetry. Unless an answer says
otherwise it exits 0 and never says anything on stderr: some agents read
that as a refusal.

``read_hooks`` reads the folder back. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ANSWERS = "answers.json"
# The rules a given answer left behind, first in line for the next hooks.
_LASTING = "lasting-answers.json"
# What was in the watched folder, beside the payload of the same name.
_WATCHED = ".watched"
# GitHub Copilot, the agent this is for, writes its log about 0.1 s late; a
# text that is not there after this long does not come while the hook runs.
_UNTIL_SECS = 2.0
_LOOK_SECS = 0.01


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("wait_secs", type=float, nargs="?", default=0.0)
    parser.add_argument("--event", default="")
    parser.add_argument("--watch", type=Path)
    parser.add_argument("--until", default="")
    args = parser.parse_args(argv)
    folder: Path = args.folder
    started = time.time_ns()
    raw = sys.stdin.buffer.read()
    payload = json.loads(raw)
    event = str(args.event or payload.get("hook_event_name") or "unknown")
    stem = f"{started}-{event}-{os.getpid()}"
    if args.watch:
        watched: dict[str, Any] = {"lines": _lines(args.watch)}
        if args.until in payload:
            watched["waited_secs"] = _wait_for(args.watch, str(payload[args.until]))
        _write(folder / f"{stem}{_WATCHED}", json.dumps(watched).encode())
    _write(folder / f"{stem}.json", raw)
    status = 0
    text = raw.decode("utf-8", errors="replace")
    for rule in [r for name in (_LASTING, ANSWERS) for r in _rules(folder / name)]:
        if rule["event"] == event and rule["contains"] in text:
            if then := rule.get("then"):
                left = [
                    {**rule, "event": e, "contains": "", "then": None} for e in then
                ]
                _write(folder / _LASTING, json.dumps(left).encode())
            if rule["answer"] is not None:
                print(json.dumps(rule["answer"]))
            status = rule.get("exit", 0)
            break
    time.sleep(args.wait_secs)
    return status


def _write(path: Path, data: bytes) -> None:
    """Write a file in one step: a hook killed half way leaves none a
    reader would take for a payload, and another hook may be reading."""
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    partial.write_bytes(data)
    partial.rename(path)


def _logs(folder: Path) -> list[Path]:
    return sorted(folder.rglob("*.jsonl"))


def _lines(folder: Path) -> dict[str, int]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes().count(b"\n")
        for path in _logs(folder)
    }


def _wait_for(folder: Path, text: str) -> float | None:
    """How long until a log holds the text; None when it does not come."""
    began = time.monotonic()
    while (waited := time.monotonic() - began) < _UNTIL_SECS:
        if any(text.encode() in path.read_bytes() for path in _logs(folder)):
            return round(waited, 3)
        time.sleep(_LOOK_SECS)
    return None


def _rules(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text()) if path.exists() else []


def read_hooks(folder: Path) -> list[dict[str, Any]]:
    """The payloads a folder holds, in the order the hooks started: the
    event, when its hook started (unix nanoseconds), the bytes it read and,
    from a hook that watched a folder, what it saw there."""
    hooks = []
    for path in folder.glob("[0-9]*-*.json"):
        started, event, _ = path.stem.split("-")
        hook = {"event": event, "started_unix_nano": started, "body": path.read_bytes()}
        watched = path.with_suffix(_WATCHED)
        if watched.exists():
            hook["watched"] = json.loads(watched.read_text())
        hooks.append(hook)
    return sorted(hooks, key=lambda h: int(h["started_unix_nano"]))


if __name__ == "__main__":
    status = 0
    try:
        status = main(sys.argv[1:])
    except (Exception, SystemExit):  # noqa: BLE001 - never disturbs the agent
        pass
    sys.exit(status)
