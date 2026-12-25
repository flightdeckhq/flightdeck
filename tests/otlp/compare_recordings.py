"""Name what two recorded versions of one agent send differently.

    python tests/otlp/compare_recordings.py <old dir> <new dir>

The directories are two of ``tests/fixtures/otlp/<agent>-<version>``. For
each scenario both have, it prints what the new one adds (``+``), no
longer has (``-``) or sends as another type (``~``):

- instrumentation scopes with their versions,
- resource attribute keys,
- log records by event name, spans by name (one of several words holds a
  value, such as "chat gpt-x", and is replaced by its operation), span
  events and metrics by name,
- per record, span, event or metric the attribute keys; one that changed on
  all the records, spans or metrics both have is named once.

It never prints a record's body or an attribute's value, except the event
name and the operation it calls an item by, so its output can
go into a commit message. Two runs of one version differ too, where the
model chose to do something else: read the output, do not gate on it.

Needs ``opentelemetry-proto``, like the recorder.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

# This file is run as a script or imported by a test.
try:
    from .recorder import SIGNALS
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from recorder import SIGNALS

from google.protobuf import json_format  # noqa: E402

# A name a program gives its spans, as opposed to one with a value in it
# ("chat gpt-x", "running tool ls").
_PLAIN_NAME = re.compile(r"[\w.:/-]+")
# Item ("record user_prompt") -> attribute key -> the types it was sent as.
Shape = dict[str, dict[str, set[str]]]


def _type(value: Any) -> str:
    """An AnyValue's type: string, int, array..."""
    return (value.WhichOneof("value") or "empty").removesuffix("_value")


def _name(name: str) -> str:
    """A span's name without what may be a value: its first word, when it
    has more than one."""
    if _PLAIN_NAME.fullmatch(name):
        return name
    first = _PLAIN_NAME.match(name)
    return f"{first.group(0) if first else ''}..."


def _logs(scope: Any) -> Iterator[tuple[str, Iterable[Any]]]:
    for record in scope.log_records:
        names = [
            a.value.string_value for a in record.attributes if a.key == "event.name"
        ]
        yield (
            f"record {record.event_name or next(iter(names), '(no event name)')}",
            record.attributes,
        )


def _spans(scope: Any) -> Iterator[tuple[str, Iterable[Any]]]:
    for span in scope.spans:
        operations = [
            a.value.string_value
            for a in span.attributes
            if a.key == "gen_ai.operation.name"
        ]
        plain = _PLAIN_NAME.fullmatch(span.name)
        name = f"span {_name(span.name) if plain or not operations else operations[0]}"
        yield name, span.attributes
        for event in span.events:
            yield f"{name} > event {_name(event.name)}", event.attributes


def _metrics(scope: Any) -> Iterator[tuple[str, Iterable[Any]]]:
    for metric in scope.metrics:
        kind = metric.WhichOneof("data")
        name = f"metric {metric.name}"
        yield name, ()
        for point in getattr(metric, kind).data_points if kind else ():
            yield name, point.attributes


_RECORDS = {
    "logs": ("resource_logs", "scope_logs", _logs),
    "traces": ("resource_spans", "scope_spans", _spans),
    "metrics": ("resource_metrics", "scope_metrics", _metrics),
}


def shape(scenario: Path) -> Shape:
    """What a recorded scenario sends: item -> attribute key -> types. The
    scopes and the resource's keys are the items "scopes" and "resource"."""
    out: Shape = defaultdict(lambda: defaultdict(set))
    for request in json.loads((scenario / "manifest.json").read_text())["requests"]:
        signal, proto = SIGNALS[request["path"]]
        raw = (scenario / request["file"]).read_bytes()
        if request["content_type"] == "application/json":
            # Trace and span ids come out wrong (OTLP's JSON writes them as
            # hex); nothing here reads them.
            export = json_format.Parse(raw, proto(), ignore_unknown_fields=True)
        else:
            export = proto.FromString(raw)
        resources, scopes, items = _RECORDS[signal]
        for resource in getattr(export, resources):
            for attribute in resource.resource.attributes:
                out["resource"][attribute.key].add(_type(attribute.value))
            for scope in getattr(resource, scopes):
                version = scope.scope.version or "(no version)"
                out["scopes"][f"{scope.scope.name} {version}"].add("scope")
                for name, attributes in items(scope):
                    keys = out[name]
                    for attribute in attributes:
                        keys[attribute.key].add(_type(attribute.value))
    return out


def _kind(item: str) -> str:
    """record, span or metric; "" for what no "every" is said of."""
    kind = item.split(" ", 1)[0]
    return kind if kind in ("record", "span", "metric") and ">" not in item else ""


def differences(old: Shape, new: Shape) -> list[str]:
    """One line per difference: what changed everywhere, then item by item."""
    out = []
    shared: dict[str, list[str]] = defaultdict(list)
    # (sign, key, detail) -> the items it is true of.
    changes: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for item in sorted(old.keys() | new.keys()):
        if item not in old:
            keys = ", ".join(sorted(new[item])) or "no attributes"
            out.append(f"+ {item} ({keys})")
            continue
        if item not in new:
            out.append(f"- {item}")
            continue
        shared[_kind(item)].append(item)
        before, after = old[item], new[item]
        for key in sorted(before.keys() | after.keys()):
            if key not in before:
                changes["+", key, ""].append(item)
            elif key not in after:
                changes["-", key, ""].append(item)
            elif before[key] != after[key]:
                types = ("/".join(sorted(side[key])) for side in (before, after))
                changes["~", key, " " + " -> ".join(types)].append(item)
    everywhere, single = [], []
    for (sign, key, detail), items in changes.items():
        for kind, of_kind in shared.items():
            found = [i for i in items if _kind(i) == kind]
            if kind and len(of_kind) > 1 and found == of_kind:
                everywhere.append(f"{sign} every {kind} in both: {key}{detail}")
            else:
                single += [f"{sign} {i}: {key}{detail}" for i in found]
    order = {"+": 0, "-": 1, "~": 2}
    by_item = sorted(out + single, key=lambda n: (n[2:].split(":")[0], order[n[0]], n))
    return sorted(everywhere) + by_item


def compare(old: Path, new: Path) -> list[str]:
    """The report on two version directories."""
    names = [{p.parent.name for p in d.glob("*/manifest.json")} for d in (old, new)]
    lines = [f"{old.name} -> {new.name}"]
    for name in sorted(names[0] & names[1]):
        found = differences(shape(old / name), shape(new / name))
        lines += ["", f"{name}:", *(f"  {d}" for d in found or ["no difference"])]
    for directory, only in ((old, names[0] - names[1]), (new, names[1] - names[0])):
        if only:
            lines += ["", f"only in {directory.name}: {', '.join(sorted(only))}"]
    return lines


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    args = parser.parse_args(argv)
    for directory in (args.old, args.new):
        if not any(directory.glob("*/manifest.json")):
            parser.error(f"no recorded scenarios in {directory}")
    print("\n".join(compare(args.old, args.new)))


if __name__ == "__main__":
    main()
