"""No two installed packages own the same file with different content.

An installer writes its packages side by side, so such a file is whichever
package's was written last, by chance and file by file: an environment that
works today has the other package's files tomorrow, or some of each, which
need not import at all. griffe 1.x and griffelib do this to each other. The
versions are then the lock's to change (``pyproject.toml``, ``uv.lock``).
"""

from __future__ import annotations

import csv
from collections import defaultdict
from importlib import metadata


def _clashes(records: dict[str, str]) -> dict[tuple[str, ...], list[str]]:
    """The files that more than one package's RECORD lists with different
    content, by the packages. A package's own metadata and bytecode are
    left out, and so is a file without a hash, which the installer made."""
    owners: dict[str, dict[str, str]] = defaultdict(dict)
    for package, record in records.items():
        for path, digest, _size in csv.reader(record.splitlines()):
            if digest and ".dist-info/" not in path and "__pycache__/" not in path:
                owners[path][package] = digest
    clashes: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for path, owned in owners.items():
        if len(set(owned.values())) > 1:
            clashes[tuple(sorted(owned))].append(path)
    return dict(clashes)


def test_no_two_installed_packages_own_the_same_file_with_different_content() -> None:
    records = {d.name: d.read_text("RECORD") or "" for d in metadata.distributions()}
    assert "pytest/__init__.py" in records["pytest"], "no RECORD was read"
    said = [
        f"{' and '.join(packages)} both install {min(files)} ({len(files)} files in all)"
        for packages, files in _clashes(records).items()
    ]
    assert said == []


def test_a_clash_is_a_file_with_two_contents() -> None:
    one = "p/__init__.py,sha256=a,1\np/same.py,sha256=s,1\nnamed-1.dist-info/RECORD,,\n"
    other = "p/__init__.py,sha256=b,1\np/same.py,sha256=s,1\nq.py,sha256=q,1\n"
    metadata_and_bytecode = (
        "x-1.dist-info/METADATA,sha256=m,1\np/__pycache__/a.pyc,sha256=n,1\np/__init__.py,,\n"
    )
    records = {"one": one, "other": other, "third": metadata_and_bytecode}
    assert _clashes(records) == {("one", "other"): ["p/__init__.py"]}
