"""A local OTLP/HTTP recorder and the scrubbing every recorded fixture gets.

Shared by the drivers that record real agents' OTLP exports
(record_claude_code.py, record_codex.py, record_gemini_cli.py,
record_genai.py, tests/agents/record_copilot.py). ``Recorder`` keeps every
request it receives; ``write_scenario`` filters, scrubs and writes them to a
fixture directory with a ``manifest.json`` naming the files in the order
they arrived, and refuses to keep a directory that fails the fixture
checks (fixture_checks.py).

- JSON requests stay JSON (OTLP's JSON writes trace and span ids as hex,
  which a protobuf round trip would turn into base64); protobuf requests
  are decoded, cleaned and re-encoded, and stored uncompressed, with the
  encoding they were sent in recorded in the manifest.
- Identity attributes (fixture_checks.PLACEHOLDERS) are replaced by fixed
  placeholders and machine paths by ``/home/user`` stand-ins, at any
  depth: attributes of records, resources, scopes, span events and links,
  exemplars, kvlist and array values.
- A driver can drop log records that describe the recording machine and
  map to nothing (``drop``).
- What an agent's hooks read in the same run goes to ``hooks/``, cleaned
  the same way (``hooks``), and the ``X-Flightdeck-Attributes`` header of a
  request into the manifest. No other header is kept: one holds a token.
- Of a coding agent's texts a recording keeps what content_rule.py says
  (``reducer``), so none of them has its system prompt, what its tools are
  for or what a real model said. ``reduce_in_place`` does the same to a
  recording made before.
- A scenario is not written when it still holds the value of a
  credential in the environment, the host name or the user running the
  recorder.

Needs ``opentelemetry-proto`` for the protobuf requests, on any protobuf
release it allows (5.x included).
"""

from __future__ import annotations

import getpass
import gzip
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

try:
    from .content_rule import Reducer, differences
    from .fixture_checks import (
        PLACEHOLDER_RAY,
        PLACEHOLDERS,
        PROVIDER_RAY,
        PROVIDER_REQUEST_ID,
        directory_problems,
        fixture_files,
        manifest_problems,
    )
    from .recorded_words import OPENCODE_RECORDS, opencode_record
except ImportError:
    # The drivers run as scripts from this directory, where its files are
    # top-level modules.
    from content_rule import Reducer, differences
    from fixture_checks import (
        PLACEHOLDER_RAY,
        PLACEHOLDERS,
        PROVIDER_RAY,
        PROVIDER_REQUEST_ID,
        directory_problems,
        fixture_files,
        manifest_problems,
    )
    from recorded_words import OPENCODE_RECORDS, opencode_record

REPO = Path(__file__).resolve().parents[2]
FAKE_HOME = "/home/user"
FAKE_PROJECT = "/home/user/project"
FAKE_REPO = f"{FAKE_HOME}/flightdeck"
# Values too generic to refuse as names of the recording machine: the
# stand-ins the scrubbing writes, and the loopback host name.
_GENERIC_NAMES = {"user", "host", "localhost"}
# The shortest host or user name refused: a shorter one would match too
# many ordinary words.
_MIN_NAME_LENGTH = 3

# The header by which an exporter declares Flightdeck's attributes.
ATTRIBUTES_HEADER = "x-flightdeck-attributes"
# The ids OpenAI gives the parts of a response: a prefix and a long hex
# string. Numbered like the request ids, so that two of them stay two.
_PROVIDER_ITEM_ID = re.compile(r"\b(resp|msg|rs|fc|ctc)_[0-9a-f]{24,}\b")
# A run of base64 this long is a provider's own blob (encrypted reasoning, a
# signature), which can hold an account's id.
_BLOB = re.compile(r"[A-Za-z0-9+/_=-]{120,}")

SIGNALS = {
    "/v1/logs": ("logs", ExportLogsServiceRequest),
    "/v1/traces": ("traces", ExportTraceServiceRequest),
    "/v1/metrics": ("metrics", ExportMetricsServiceRequest),
}

# A log record a driver drops: (its body when a string, its string
# attributes) -> True to drop it.
Drop = Callable[[Any, dict[str, Any]], bool]


def _keep_all(name: Any, attrs: dict[str, Any]) -> bool:
    return False


class Recorder(http.server.ThreadingHTTPServer):
    """An OTLP/HTTP endpoint on the loopback interface that keeps every
    request it receives."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.last = time.monotonic()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def start(self) -> None:
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def wait_quiet(self, quiet_secs: float, deadline_secs: float) -> None:
        """Return once no request has arrived for ``quiet_secs``, or after
        ``deadline_secs`` in all."""
        deadline = time.monotonic() + deadline_secs
        while time.monotonic() < deadline:
            with self.lock:
                if time.monotonic() - self.last >= quiet_secs:
                    return
            time.sleep(0.2)


class _Handler(http.server.BaseHTTPRequestHandler):
    server: Recorder

    def _body(self) -> bytes:
        if "chunked" not in (self.headers.get("transfer-encoding") or "").lower():
            return self.rfile.read(int(self.headers.get("content-length") or 0))
        # Node's exporters do not say how long a request is.
        body = b""
        while size := int(self.rfile.readline().split(b";")[0], 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        while self.rfile.readline().strip():
            pass  # trailers
        return body

    def do_POST(self) -> None:
        body = self._body()
        encoding = (self.headers.get("content-encoding") or "").lower()
        if encoding == "gzip":
            body = gzip.decompress(body)
        with self.server.lock:
            self.server.requests.append(
                {
                    "path": self.path,
                    "content_type": (self.headers.get("content-type") or "").split(";")[
                        0
                    ],
                    "content_encoding": encoding or None,
                    "attributes_header": self.headers.get(ATTRIBUTES_HEADER),
                    # For the driver to look at; never written.
                    "authorization": self.headers.get("authorization"),
                    "received_unix_nano": str(time.time_ns()),
                    "body": body,
                }
            )
            self.server.last = time.monotonic()
        self.send_response(200)
        self.send_header(
            "Content-Type", self.headers.get("content-type") or "application/json"
        )
        self.end_headers()
        self.wfile.write(
            b"{}" if "json" in (self.headers.get("content-type") or "") else b""
        )

    def log_message(self, *args: Any) -> None:
        pass


def dashed(path: Path | str) -> str:
    """A path in the form Claude Code names a project directory by
    (``/home/a/repo`` -> ``-home-a-repo``)."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def checkout_roots() -> list[Path]:
    """This repository's working tree and, when it is a linked worktree,
    the main checkout it belongs to: either can appear in a recording."""
    roots = [REPO]
    try:
        common = subprocess.run(
            [
                "git",
                "-C",
                str(REPO),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return roots
    main = Path(common).parent
    if common and main != REPO:
        roots.append(main)
    return roots


def scrubber(
    work: Path, *interpreters: str, extra: Mapping[str, str] | None = None
) -> Callable[[str], str]:
    """A function that replaces the recording machine's paths in a string:
    the scenario's working directory, this repository's checkouts, the
    home directory (each also in the dashed form Claude Code names a
    project by), the Python interpreters that ran, and what a driver adds
    (``extra``: the text to replace -> its stand-in)."""
    roots = checkout_roots()
    pairs = sorted(
        [
            (dashed(work), "-home-user-project"),
            *((dashed(root), dashed(FAKE_REPO)) for root in roots),
            (dashed(Path.home()), "-home-user"),
            (str(work), FAKE_PROJECT),
            *((str(root), FAKE_REPO) for root in roots),
            (str(Path.home()), FAKE_HOME),
            *((p, "/usr/bin/python3") for p in (sys.executable, *interpreters)),
            *(extra or {}).items(),
        ],
        key=lambda p: -len(p[0]),
    )

    def scrub(text: str) -> str:
        for old, new in pairs:
            text = text.replace(old, new)
        return text

    return scrub


def without_provider_ids(scrub: Callable[[str], str]) -> Callable[[str], str]:
    """``scrub``, then OpenAI's request ids, the ids of a response and its
    parts, and Cloudflare's ray ids (whose suffix names the data centre
    nearest to the recording machine) replaced. An id becomes the number
    it was first seen as, so the ones that were equal stay equal; use one
    returned function for a whole scenario."""
    numbers: dict[str, str] = {}

    def number(match: re.Match[str]) -> str:
        old = match.group(0)
        if old not in numbers:
            prefix = old.split("_", 1)[0]
            seen = sum(1 for k in numbers if k.startswith(f"{prefix}_"))
            numbers[old] = f"{prefix}_{seen + 1:032d}"
        return numbers[old]

    def clean(text: str) -> str:
        text = PROVIDER_REQUEST_ID.sub(number, scrub(text))
        text = _PROVIDER_ITEM_ID.sub(number, text)
        return PROVIDER_RAY.sub(PLACEHOLDER_RAY, text)

    return clean


def without_blobs(text: str, keep: re.Pattern[str] | None = None) -> str:
    """``text`` with every provider's blob replaced, but for a run that is
    all ``keep``."""
    return _BLOB.sub(
        lambda m: m[0] if keep and keep.fullmatch(m[0]) else "[opaque]", text
    )


def secret_values() -> list[str]:
    """The values of this process's environment variables that hold
    credentials (``*_API_KEY``, ``*_TOKEN``, ``*_SECRET``...), which a
    fixture must never contain."""
    return [
        value
        for name, value in os.environ.items()
        if re.search(r"(KEY|TOKEN|SECRET|PASSWORD)", name) and len(value) >= 12
    ]


def machine_values() -> dict[str, str]:
    """What names the recording machine and that no pattern recognises,
    by description: its host name (and that name's first label), the user
    running the recorder, and this repository's checkouts in the dashed
    form a Claude Code project directory takes (which the scrubbing
    replaces, so finding one means a form it missed). A fixture holding
    any of them, as a whole word in any case, is not written."""
    names: dict[str, str] = {}
    host = socket.gethostname()
    for value in (host, host.split(".")[0]):
        names[f"the host name {value!r}"] = value
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        user = ""
    names[f"the user name {user!r}"] = user
    for root in checkout_roots():
        names[f"the checkout path {dashed(root)!r}"] = dashed(root)
    return {
        label: value
        for label, value in names.items()
        if len(value) >= _MIN_NAME_LENGTH and value.lower() not in _GENERIC_NAMES
    }


# -- JSON requests -----------------------------------------------------------


def json_value(v: Any) -> Any:
    """The value an OTLP JSON AnyValue holds."""
    return next(iter(v.values())) if isinstance(v, dict) and v else None


def _clean_json_tree(node: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(node, dict):
        key = node.get("key")
        if (
            isinstance(key, str)
            and key in PLACEHOLDERS
            and isinstance(node.get("value"), dict)
        ):
            return {**node, "value": {"stringValue": PLACEHOLDERS[key]}}
        return {scrub(k): _clean_json_tree(v, scrub) for k, v in node.items()}
    if isinstance(node, list):
        return [_clean_json_tree(v, scrub) for v in node]
    if isinstance(node, str):
        return scrub(node)
    return node


def clean_json(
    signal: str, doc: dict[str, Any], scrub: Callable[[str], str], drop: Drop
) -> dict[str, Any]:
    top, scopes, items = {
        "logs": ("resourceLogs", "scopeLogs", "logRecords"),
        "traces": ("resourceSpans", "scopeSpans", "spans"),
        "metrics": ("resourceMetrics", "scopeMetrics", "metrics"),
    }[signal]
    for res in doc.get(top, []):
        for scope in res.get(scopes, []):
            if signal == "logs":
                scope[items] = [
                    r
                    for r in scope.get(items, [])
                    if not drop(
                        (r.get("body") or {}).get("stringValue"),
                        {
                            a["key"]: json_value(a.get("value"))
                            for a in r.get("attributes", [])
                        },
                    )
                ]
        res[scopes] = [s for s in res.get(scopes, []) if s.get(items)]
    doc[top] = [r for r in doc.get(top, []) if r.get(scopes)]
    cleaned: dict[str, Any] = _clean_json_tree(doc, scrub)
    return cleaned


def log_records(requests: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The attributes of every log record in what a ``Recorder`` received,
    by the time the agent observed it."""
    found: list[tuple[int, dict[str, Any]]] = []
    for request in requests:
        if request["path"] != "/v1/logs":
            continue
        if request["content_type"] == "application/json":
            for resource in json.loads(request["body"]).get("resourceLogs", []):
                for scope in resource.get("scopeLogs", []):
                    for r in scope.get("logRecords", []):
                        attrs = {
                            a["key"]: json_value(a.get("value"))
                            for a in r.get("attributes", [])
                        }
                        found.append((int(r.get("observedTimeUnixNano") or 0), attrs))
            continue
        for resource in ExportLogsServiceRequest.FromString(
            request["body"]
        ).resource_logs:
            for scope in resource.scope_logs:
                for r in scope.log_records:
                    attrs = {
                        a.key: getattr(a.value, a.value.WhichOneof("value") or "", None)
                        for a in r.attributes
                    }
                    found.append((r.observed_time_unix_nano, attrs))
    return [attrs for _, attrs in sorted(found, key=lambda f: f[0])]


# -- protobuf requests -------------------------------------------------------


def _is_repeated(field: Any) -> bool:
    """Whether a protobuf field descriptor is a repeated field, on every
    protobuf release opentelemetry-proto allows: 7 removed ``label`` in
    favour of ``is_repeated``, which 5.x does not have."""
    flag = getattr(field, "is_repeated", None)
    if flag is not None:
        return bool(flag)
    from google.protobuf.descriptor import FieldDescriptor

    return bool(field.label == FieldDescriptor.LABEL_REPEATED)


def _clean_pb_tree(msg: Any, scrub: Callable[[str], str]) -> None:
    from google.protobuf.descriptor import FieldDescriptor

    if (
        msg.DESCRIPTOR.full_name == "opentelemetry.proto.common.v1.KeyValue"
        and msg.key in PLACEHOLDERS
    ):
        msg.value.Clear()
        msg.value.string_value = PLACEHOLDERS[msg.key]
        return
    for field, value in msg.ListFields():
        repeated = _is_repeated(field)
        if field.type == FieldDescriptor.TYPE_STRING:
            if repeated:
                for i, item in enumerate(value):
                    value[i] = scrub(item)
            else:
                setattr(msg, field.name, scrub(value))
        elif field.type == FieldDescriptor.TYPE_MESSAGE:
            for item in value if repeated else [value]:
                _clean_pb_tree(item, scrub)


def clean_pb(signal: str, msg: Any, scrub: Callable[[str], str], drop: Drop) -> Any:
    top, scopes, items = {
        "logs": ("resource_logs", "scope_logs", "log_records"),
        "traces": ("resource_spans", "scope_spans", "spans"),
        "metrics": ("resource_metrics", "scope_metrics", "metrics"),
    }[signal]
    for res in getattr(msg, top):
        for scope in getattr(res, scopes):
            if signal == "logs":
                kept = [
                    r
                    for r in scope.log_records
                    if not drop(
                        r.body.string_value,
                        {a.key: a.value.string_value for a in r.attributes},
                    )
                ]
                del scope.log_records[:]
                scope.log_records.extend(kept)
        kept_scopes = [s for s in getattr(res, scopes) if len(getattr(s, items))]
        del getattr(res, scopes)[:]
        getattr(res, scopes).extend(kept_scopes)
    kept_res = [r for r in getattr(msg, top) if len(getattr(r, scopes))]
    del getattr(msg, top)[:]
    getattr(msg, top).extend(kept_res)
    _clean_pb_tree(msg, scrub)
    return msg


# -- the texts of a recording --------------------------------------------------


def _reduce_pb(msg: Any, reducer: Reducer, path: tuple[str, ...] = ()) -> None:
    """``reducer.tree`` for a protobuf message, in place."""
    from google.protobuf.descriptor import FieldDescriptor

    if msg.DESCRIPTOR.full_name == "opentelemetry.proto.common.v1.KeyValue":
        _reduce_pb(msg.value, reducer, (*path, msg.key))
        return
    for field, value in msg.ListFields():
        at, repeated = (*path, field.name), _is_repeated(field)
        if field.type == FieldDescriptor.TYPE_STRING:
            if repeated:
                for i, item in enumerate(value):
                    value[i] = reducer.leaf(item, at)
            else:
                setattr(msg, field.name, reducer.leaf(value, at))
        elif field.name == "bytes_value":
            msg.bytes_value = b""
        elif field.type == FieldDescriptor.TYPE_MESSAGE:
            for item in value if repeated else [value]:
                _reduce_pb(item, reducer, at)


def _export(path: Path) -> Any:
    """The protobuf request in a file, whose name says which signal it is."""
    [proto] = [p for s, p in SIGNALS.values() if path.stem.endswith(f"-{s}")]
    return proto.FromString(path.read_bytes())


def _reduced(name: str, doc: Any, reducer: Reducer) -> Any:
    if Path(name).name == OPENCODE_RECORDS:
        return opencode_record(doc, reducer)
    if name == "manifest.json":
        # The rest of a manifest is the recorder's own words.
        return {k: reducer.tree(v, (k,)) if k == "runs" else v for k, v in doc.items()}
    return reducer.tree(doc)


def content_problems(scenario: Path, reducer: Reducer) -> list[str]:
    """The texts of a scenario that the rule does not keep: the file, the
    line and the field, never the text."""
    out: list[str] = []
    for path in fixture_files(scenario):
        name = path.relative_to(scenario).as_posix()
        if path.suffix == ".pb":
            message = _export(path)
            size = message.ByteSize()
            message.DiscardUnknownFields()
            if message.ByteSize() != size:
                out.append(f"{name}: a field this opentelemetry-proto does not know")
            docs = [(name, MessageToDict(message))]
        elif path.suffix == ".jsonl":
            lines = path.read_text().splitlines()
            docs = [(f"{name}:{n}", json.loads(t)) for n, t in enumerate(lines, 1)]
        else:
            docs = [(name, json.loads(path.read_text()))]
        for where, doc in docs:
            found = differences(doc, _reduced(name, doc, reducer))
            out += [f"{where}: {field}" for field in found]
    return out


def reduce_in_place(scenario: Path, reducer: Reducer) -> list[str]:
    """Reduce a recording that is there, and return the files that changed.
    Nothing is written unless all of it can be read."""
    changed: dict[Path, bytes] = {}
    for path in fixture_files(scenario):
        name = path.relative_to(scenario).as_posix()
        if path.suffix == ".pb":
            message = _export(path)
            before = message.SerializeToString()
            _reduce_pb(message, reducer)
            if (after := message.SerializeToString()) != before:
                changed[path] = after
            continue
        lines = path.suffix == ".jsonl"
        text = path.read_text()
        docs = [json.loads(t) for t in (text.splitlines() if lines else [text])]
        reduced = [_reduced(name, doc, reducer) for doc in docs]
        if reduced != docs:
            changed[path] = "".join(_dumped(d, lines) for d in reduced).encode()
    for path, data in changed.items():
        path.write_bytes(data)
    return [path.relative_to(scenario).as_posix() for path in changed]


def _dumped(doc: Any, line: bool = False) -> str:
    """A document as the recorders write it: one of a list on a line of its
    own, any other indented."""
    if line:
        return json.dumps(doc, separators=(",", ":")) + "\n"
    return json.dumps(doc, indent=1) + "\n"


# -- writing a scenario --------------------------------------------------------


def write_scenario(
    requests: list[dict[str, Any]],
    out_dir: Path,
    manifest: dict[str, Any],
    scrub: Callable[[str], str],
    drop: Drop = _keep_all,
    hooks: Sequence[dict[str, Any]] = (),
    files: Mapping[str, Sequence[Any]] | None = None,
    reducer: Reducer | None = None,
) -> list[dict[str, Any]]:
    """Write the recorded requests, cleaned, to ``out_dir`` with a
    ``manifest.json`` (``manifest`` plus the list of requests), and return
    the scenario's JSON log documents. ``hooks`` are the payloads the
    agent's hooks read, as ``tests/agents/record_hook.py`` returns them.
    ``files`` are logs the agent wrote itself: a path below ``out_dir`` ->
    its records, written one to a line. ``reducer`` takes the texts out that
    a recording does not keep; without one nothing of a coding agent is
    written. Nothing is kept when the result fails the fixture checks, names
    this machine (``machine_values``) or holds a credential of this
    environment."""
    if "agent" in manifest and reducer is None:
        raise SystemExit(
            f"{out_dir.name} not written: nothing says which of its texts stay"
        )

    def reduced(name: str, doc: Any) -> Any:
        return _reduced(name, doc, reducer) if reducer else doc

    out_dir.mkdir(parents=True)
    manifest = {**reduced("manifest.json", manifest), "requests": []}
    log_docs: list[dict[str, Any]] = []
    for req in requests:
        signal, proto = SIGNALS[req["path"]]
        if req["content_type"] == "application/json":
            doc = clean_json(signal, json.loads(req["body"]), scrub, drop)
            if not any(doc.values()):
                continue  # every record was dropped
            if signal == "logs":
                log_docs.append(doc)
            name = f"{len(manifest['requests']) + 1:03d}-{signal}.json"
            (out_dir / name).write_text(_dumped(reduced(name, doc)))
        else:
            msg = proto()
            msg.ParseFromString(req["body"])
            clean_pb(signal, msg, scrub, drop)
            if not msg.ByteSize():
                continue  # every record was dropped
            if reducer:
                _reduce_pb(msg, reducer)
            name = f"{len(manifest['requests']) + 1:03d}-{signal}.pb"
            (out_dir / name).write_bytes(msg.SerializeToString())
        manifest["requests"].append(
            {
                "file": name,
                "path": req["path"],
                "content_type": req["content_type"],
                "sent_encoding": req["content_encoding"],
                **(
                    {"attributes_header": scrub(req["attributes_header"])}
                    if req.get("attributes_header")
                    else {}
                ),
                **(
                    {"received_unix_nano": req["received_unix_nano"]}
                    if req.get("received_unix_nano")
                    else {}
                ),
            }
        )
    if hooks:
        (out_dir / "hooks").mkdir()
        manifest["hooks"] = []
        for i, hook in enumerate(hooks, 1):
            name = f"hooks/{i:02d}-{hook['event']}.json"
            payload = _clean_json_tree(json.loads(hook["body"]), scrub)
            (out_dir / name).write_text(_dumped(reduced(name, payload)))
            manifest["hooks"].append(
                {
                    "file": name,
                    "event": hook["event"],
                    "started_unix_nano": hook["started_unix_nano"],
                    **({"watched": hook["watched"]} if hook.get("watched") else {}),
                }
            )
    if files:
        manifest["files"] = [{"file": name} for name in files]
        for name, records in files.items():
            path = out_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            cleaned = (reduced(name, _clean_json_tree(r, scrub)) for r in records)
            path.write_text("".join(_dumped(r, line=True) for r in cleaned))
    (out_dir / "manifest.json").write_text(_dumped(manifest))
    leaks = directory_problems(out_dir, machine_values())
    if "agent" in manifest:
        leaks += manifest_problems(out_dir)
    if reducer:
        leaks += content_problems(out_dir, reducer)
    written = b"".join(p.read_bytes() for p in fixture_files(out_dir))
    if any(secret.encode() in written for secret in secret_values()):
        leaks.append("a credential from this environment")
    if leaks:
        shutil.rmtree(out_dir)
        raise SystemExit(
            f"{out_dir.name} not written; its output fails the fixture checks: {leaks}"
        )
    return log_docs
