"""Reduce recordings that are there to the texts a committed one may hold.

    python tests/otlp/reduce_recording.py <folder> ...

A folder is a scenario or holds scenarios, at any depth, of Claude Code's
OpenTelemetry export, Codex, Gemini CLI or OpenCode. The recorders do this
before they write; the command is for a recording made with an older one. Run
it on a copy outside the repository and commit only the result: a commit
stays in the history, also when a later one corrects it.

What content_rule.py keeps is left as it is, so a second run changes nothing.
It writes nothing in a scenario it cannot read whole, and names the files it
changed, never a text.

Needs ``opentelemetry-proto``: the environment of the sensor's dev
dependencies has it.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

# Its neighbours are not on the path when it is run from elsewhere.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from recorded_words import AGENTS, reducer_of  # noqa: E402
from recorder import content_problems, reduce_in_place  # noqa: E402


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("folders", type=Path, nargs="+")
    args = parser.parse_args(argv)
    for folder in args.folders:
        manifests = sorted(folder.rglob("manifest.json"))
        if not manifests:
            parser.error(f"no manifest.json in {folder}")
        for path in manifests:
            manifest = json.loads(path.read_text())
            agent = manifest.get("agent")
            if agent not in AGENTS:
                parser.error(f"{path}: agent {agent!r} is none of {sorted(AGENTS)}")
            reducer = reducer_of(AGENTS[agent], manifest)
            changed = reduce_in_place(path.parent, reducer)
            if left := content_problems(path.parent, reducer):
                raise SystemExit(f"{path.parent} still holds texts: {left}")
            print(f"{path.parent}: {', '.join(changed) or 'nothing to reduce'}")


if __name__ == "__main__":
    main()
