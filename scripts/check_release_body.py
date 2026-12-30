#!/usr/bin/env python3
"""Checks that goreleaser would publish the release notes exactly as given.

    python3 scripts/release_notes.py v0.12.0 -o notes.md
    python3 scripts/check_release_body.py v0.12.0 notes.md

goreleaser reads the file behind --release-notes in its changelog step.
When .goreleaser.yaml disables that step the file is never read, and the
release is published with an empty body and no error. A snapshot always
skips the step, so `goreleaser release --snapshot` cannot show what a
release would say.

This runs `goreleaser release` without publishing (--skip=publish, which
needs no token) on a configuration made of the two sections of
.goreleaser.yaml that decide the body, `changelog` and `release`, with
nothing to build. Its one "signature" is the body: goreleaser hands
{{ .ReleaseNotes }}, the text it would publish, to `tee`. The check fails
when that text is empty or not the notes, when the `release` section adds
a header or a footer to it, and when it is longer than GitHub accepts.

Needs goreleaser on PATH (the version ci.yml's release-snapshot job pins).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / ".goreleaser.yaml"

# GitHub refuses a longer release body, so goreleaser cuts it there and
# ends it with "..." (maxReleaseBodyLength in its client, in bytes).
MAX_BODY_BYTES = 125_000

# One run builds and uploads nothing and takes about a second; a minute
# only bounds a goreleaser that hangs.
GORELEASER_TIMEOUT_SECONDS = 60

# The sections of .goreleaser.yaml that decide the release's body.
BODY_SECTIONS = ("changelog", "release")

# What goreleaser needs around those two sections to reach its signing
# step: no build, and one file to checksum, so there is one artifact to
# "sign".
PROBE = """\
version: 2
project_name: flightdeck
dist: {dist}
builds:
  - skip: true
checksum:
  name_template: checksums.txt
  extra_files:
    - glob: VERSION
signs:
  - cmd: tee
    artifacts: checksum
    args: ["${{signature}}"]
    signature: release-body.md
    stdin: "{{{{ .ReleaseNotes }}}}"
"""


def top_level_section(config: str, key: str) -> str:
    """The lines of one top-level key of a YAML file, as written; "" without it."""
    lines: list[str] = []
    inside = False
    for line in config.splitlines(keepends=True):
        if re.match(r"[A-Za-z_]", line):
            inside = line.startswith(f"{key}:")
        if inside:
            lines.append(line)
    return "".join(lines)


def body_from_goreleaser(config: str, tag: str, notes_file: Path) -> str:
    """The release notes goreleaser would publish for ``tag`` under ``config``."""
    sections = "".join(top_level_section(config, key) for key in BODY_SECTIONS)
    # Publishing is skipped, and goreleaser gets no token to do it with.
    tokens = ("GITHUB_TOKEN", "GITLAB_TOKEN", "GITEA_TOKEN")
    env = {name: value for name, value in os.environ.items() if name not in tokens}
    env["GORELEASER_CURRENT_TAG"] = tag
    with tempfile.TemporaryDirectory() as tmp:
        dist = Path(tmp) / "dist"
        probe = Path(tmp) / "goreleaser.yaml"
        # A JSON string is a YAML string.
        probe.write_text(PROBE.format(dist=json.dumps(str(dist))) + sections, encoding="utf-8")
        # validate: the tag need not exist yet, nor the tree be clean.
        run = subprocess.run(
            [
                "goreleaser",
                "release",
                f"--config={probe}",
                "--skip=publish,validate,archive",
                f"--release-notes={notes_file.resolve()}",
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            timeout=GORELEASER_TIMEOUT_SECONDS,
            check=False,
        )
        body = dist / "release-body.md"
        if run.returncode != 0 or not body.is_file():
            sys.exit(f"{run.stdout}\ngoreleaser exited {run.returncode} without a release body")
        return body.read_bytes().decode("utf-8")


def problem(config: str, notes: str, body: str) -> str | None:
    """Why the published release would not carry exactly the notes, or None."""
    if not body.strip():
        return "goreleaser would publish an empty release body: it did not read the notes file"
    if body != notes:
        return "goreleaser would publish a release body that differs from the notes file"
    if re.search(r"^\s+(header|footer):", top_level_section(config, "release"), re.MULTILINE):
        return "the release section of .goreleaser.yaml adds a header or a footer to the notes"
    # goreleaser ends the body with a newline of its own.
    size = len(body.encode("utf-8")) + 1
    if size > MAX_BODY_BYTES:
        return f"the release body is {size} bytes: goreleaser cuts it at {MAX_BODY_BYTES}"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tag", help="the release tag, vX.Y.Z or vX.Y.Z-rc.1")
    parser.add_argument("notes", type=Path, help="the file scripts/release_notes.py wrote")
    args = parser.parse_args()
    config = CONFIG.read_text(encoding="utf-8")
    notes = args.notes.read_bytes().decode("utf-8")
    found = problem(config, notes, body_from_goreleaser(config, args.tag, args.notes))
    if found:
        sys.exit(found)
    print(f"goreleaser would publish {args.tag} with the {len(notes)} characters of {args.notes}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
