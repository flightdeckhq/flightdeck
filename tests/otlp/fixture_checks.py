"""Checks that a recorded fixture holds nothing of the recording machine or
of the accounts and keys it ran with, and says where it came from.

Two trees: ``tests/fixtures/otlp`` (what exports OpenTelemetry) and
``tests/fixtures/agents`` (coding agents that report another way), each
``<agent>-<version>/<scenario>/manifest.json`` with its files beside it.

Shared by the recorders (tests/otlp/recorder.py, used by
record_claude_code.py, record_codex.py, record_gemini_cli.py,
record_genai.py and tests/agents/record_copilot.py), which refuse to write a
scenario that fails them, and by tests/integration/test_otlp_fixtures.py.
Dependency-free: protobuf files are read with a minimal wire-format
walker, so the checks run where opentelemetry-proto is not installed.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

# The values the recorder puts in place of identity and machine
# attributes; any other value under these keys is a leak.
PLACEHOLDERS = {
    "user.email": "user@example.com",
    "user.account_uuid": "00000000-0000-4000-8000-000000000001",
    "user.account_id": "user_000000000000000000000001",
    "user.id": "0" * 64,
    "organization.id": "00000000-0000-4000-8000-000000000002",
    "os.version": "6.6.0",
    "wsl.version": "2",
    "host.name": "host",
    # The machine id, which Claude Code sends beside the host name.
    "host.id": "0" * 32,
    # The account a provider SDK records on its own spans (the Anthropic
    # Python SDK's anthropic.messages.create).
    "anthropic.organization.id": "00000000-0000-4000-8000-000000000003",
    "anthropic.workspace.id": "wrkspc_000000000000000000000001",
    # Gemini CLI: the operating system's user, the id it gives an
    # installation, and the kernel's version.
    "process.owner": "user",
    "installation.id": "00000000-0000-4000-8000-000000000004",
    "os_release": "6.6.0",
}
# The heap Gemini CLI starts itself again with is half the machine's memory;
# the recorder writes this instead.
HEAP_FLAG = "--max-old-space-size=4096"
# What may stand before the words of the command in process.command_args:
# the interpreter and the program, at the recorder's stand-in paths.
_LAUNCHER = re.compile(rf"/usr/[\w./@-]+|{re.escape(HEAP_FLAG)}")
# Google's id of one answer, in the answer's JSON; the recorder numbers them.
_GOOGLE_RESPONSE_ID = re.compile(r'responseId[\\]*"\s*:\s*[\\]*"(?!response_\d{4}\b)')
# A Google Cloud project, as an error of the Gemini API names it.
_GOOGLE_PROJECT = re.compile(r"\b(?:projects/|project_number:|project )\d{6,}\b")
# OpenAI's id of one request: with it, the provider finds the account. Not
# matched: Anthropic's ids, which are not hex, and the zero-padded numbers
# the recorder writes in place of these.
PROVIDER_REQUEST_ID = re.compile(r"\breq_(?!0{16})[0-9a-f]{32}\b")
# Cloudflare's id of a request, which ends in the code of the airport
# nearest to whoever sent it, and what the recorder writes instead.
PROVIDER_RAY = re.compile(r"\b(?!0{16})[0-9a-f]{16}-[A-Z]{3}\b")
PLACEHOLDER_RAY = "0" * 16 + "-XXX"
DROPPED_EVENTS = {"claude_code.managed_settings_resolved", "claude_code.plugin_loaded"}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Credentials and account ids, by their published shapes: an Anthropic or
# OpenAI API key (sk-...), a Google API key of either form, an OpenAI
# organization or project id, an AWS access key id, a Google OAuth access
# token, a GitHub token, a Flightdeck token.
CREDENTIAL = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{20,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|AQ\.[0-9A-Za-z_-]{30,}"
    r"|org-[A-Za-z0-9]{20,}"
    r"|proj_[A-Za-z0-9]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|ya29\.[0-9A-Za-z_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|ftd_\w{16,})"
)
HOME = re.compile(r"/home/([^/\s\"']+)")
# A home directory in the dashed form Claude Code names a project
# directory by (/home/alice/repo -> -home-alice-repo), as a path component.
DASHED_HOME = re.compile(r"(?:^|/)-(?:home|Users|mnt-[a-z]-Users)-([^-/\s\"']+)")
# A home directory written ~name/.
TILDE_HOME = re.compile(r"(?<![\w~])~([A-Za-z][A-Za-z0-9._-]*)/")
# Paths that only a real machine has: WSL drives, Windows and macOS home
# directories, root's home, macOS per-user temporary directories.
FORBIDDEN = ("/mnt/", "C:\\", "/Users/", "/root/", "/var/folders/")
# Control characters a string value may hold and still be text.
_TEXT_CONTROLS = ("\n", "\r", "\t")
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
TREES = (FIXTURES / "otlp", FIXTURES / "agents")
# The coding agents a fixture can be of, by connector id: the coding types
# of contracts/client_types.json (a test compares the two).
AGENTS = {"claude-code", "codex", "opencode", "gemini-cli", "copilot", "cursor"}
# The origin of a scenario nobody recorded.
WRITTEN = "written from source"
# The agents that can have such scenarios, each only under <agent>-docs-<date>/.
# The rule for recorded texts (content_rule.py) asks nothing of one, so a
# recording of any other agent could get past the rule by this origin.
HAND_WRITTEN = {"cursor"}
# Where a coding agent's payloads came from, and what each origin has to
# state beside itself.
SOURCES: dict[str, tuple[str, ...]] = {
    # This repository's recorder ran the real program.
    "recorded": (),
    # A copy of recorded requests changed by hand, for what no recording
    # shows.
    "edited recording": ("edited_from", "edits"),
    "third-party capture": ("project", "licence"),
    WRITTEN: ("written_from",),
}
# Recorded before a manifest said where it came from.
_BEFORE_SOURCES = {"claude-code-2.1.316"}
# The lists of a manifest that name files: OTLP requests, what the agent's
# hooks read, and any other payload.
_FILE_LISTS = ("requests", "hooks", "files")

# What the protobuf walker reports as the value of a KeyValue whose value
# is not a string, so a placeholder key holding a number is still caught.
NOT_A_STRING = "<not a string>"


# -- protobuf wire format ------------------------------------------------------


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf) or shift > 63:
            raise ValueError("bad varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """The fields of a message, or ValueError when buf is not one."""
    out: list[tuple[int, int, Any]] = []
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise ValueError("field 0")
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 1:
            value, i = buf[i : i + 8], i + 8
        elif wire == 5:
            value, i = buf[i : i + 4], i + 4
        elif wire == 2:
            size, i = _varint(buf, i)
            if i + size > len(buf):
                raise ValueError("bad length")
            value, i = buf[i : i + size], i + size
        else:
            raise ValueError(f"wire type {wire}")
        out.append((number, wire, value))
    if i != len(buf):
        raise ValueError("trailing bytes")
    return out


def _as_message(buf: bytes) -> list[tuple[int, int, Any]] | None:
    try:
        return _fields(buf) if buf else None
    except ValueError:
        return None


def _as_text(buf: bytes) -> str | None:
    try:
        text = buf.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if text.isprintable() or any(c in text for c in _TEXT_CONTROLS):
        return text
    return None


def _pb_walk(buf: bytes) -> Iterator[tuple[str, Any]]:
    """("text", s) for every string-looking value (bytes values included)
    and ("kv", (key, value)) for every OTLP KeyValue: its string value, or
    NOT_A_STRING for any other value."""
    fields = _as_message(buf)
    if fields is None:
        return
    # KeyValue: field 1 = key (string), field 2 = AnyValue whose field 1
    # is string_value (an empty AnyValue is an empty field 2).
    if len(fields) == 2 and fields[0][:2] == (1, 2) and fields[1][:2] == (2, 2):
        key = _as_text(fields[0][2])
        inner = _as_message(fields[1][2]) or []
        if key is not None:
            value = (
                _as_text(inner[0][2])
                if len(inner) == 1 and inner[0][:2] == (1, 2)
                else None
            )
            yield "kv", (key, NOT_A_STRING if value is None else value)
    for _, wire, value in fields:
        if wire != 2:
            continue
        text = _as_text(value)
        if text is not None:
            yield "text", text
        yield from _pb_walk(value)


# -- JSON ---------------------------------------------------------------------------


def _json_walk(doc: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(doc, dict):
        if isinstance(doc.get("key"), str) and isinstance(doc.get("value"), dict):
            value = next(iter(doc["value"].values()), None) if doc["value"] else None
            if isinstance(value, str):
                yield "kv", (doc["key"], value)
        if isinstance(doc.get("bytesValue"), str):
            # OTLP JSON writes a bytes AnyValue as base64; what it encodes
            # is checked like any other string.
            try:
                raw = base64.b64decode(doc["bytesValue"], validate=True)
            except (binascii.Error, ValueError):
                raw = b""
            text = _as_text(raw) if raw else None
            if text is not None:
                yield "text", text
        for k, v in doc.items():
            yield "text", k
            yield from _json_walk(v)
    elif isinstance(doc, list):
        for v in doc:
            yield from _json_walk(v)
    elif isinstance(doc, str):
        yield "text", doc


def _whole_word(value: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])", re.IGNORECASE
    )


def problems(path: Path, machine: Mapping[str, str] | None = None) -> list[str]:
    """What in one fixture file would leak the recording machine.

    ``machine`` maps a description to a value that names the machine doing
    the recording (its host name, the user running the recorder); the
    recorder passes it, so a value no pattern can recognise is still
    caught. It is matched as a whole word, ignoring case."""
    out: list[str] = []
    data = path.read_bytes()
    if path.suffix == ".pb":
        if not data:
            return [f"{path.name}: empty protobuf"]
        items = list(_pb_walk(data))
    elif path.suffix == ".jsonl":
        lines = data.decode("utf-8").splitlines()
        items = [i for n in lines if n.strip() for i in _json_walk(json.loads(n))]
    elif path.suffix != ".json":
        items = [("text", data.decode("utf-8", errors="replace"))]
    else:
        items = list(_json_walk(json.loads(data)))
    named = [(label, _whole_word(v)) for label, v in (machine or {}).items() if v]
    for kind, item in items:
        if kind == "kv":
            key, value = item
            if key in PLACEHOLDERS and value != PLACEHOLDERS[key]:
                out.append(f"{path.name}: {key} is not its placeholder")
            if value in DROPPED_EVENTS:
                out.append(f"{path.name}: dropped record type {value}")
            if key == "server_scope" and value == "claudeai":
                out.append(f"{path.name}: a claude.ai connector record")
            continue
        text = item
        if text in DROPPED_EVENTS:
            out.append(f"{path.name}: dropped record type {text}")
        for email in EMAIL.findall(text):
            if email != PLACEHOLDERS["user.email"]:
                out.append(f"{path.name}: email address {email!r}")
        if CREDENTIAL.search(text):
            # The match itself is not repeated: it may be a live key.
            out.append(f"{path.name}: a provider API key, token or account id")
        if any(
            p.search(text)
            for p in (PROVIDER_REQUEST_ID, PROVIDER_RAY, _GOOGLE_RESPONSE_ID)
        ):
            out.append(f"{path.name}: a provider's request id")
        if _GOOGLE_PROJECT.search(text):
            out.append(f"{path.name}: a Google Cloud project")
        for user in HOME.findall(text):
            if user != "user":
                out.append(f"{path.name}: home directory /home/{user}")
        for user in DASHED_HOME.findall(text) + TILDE_HOME.findall(text):
            if user != "user":
                out.append(f"{path.name}: home directory of {user!r}")
        for needle in FORBIDDEN:
            if needle in text:
                out.append(f"{path.name}: machine path {needle!r}")
        for label, pattern in named:
            if pattern.search(text):
                out.append(f"{path.name}: {label}")
    return sorted(set(out))


def scenarios() -> list[Path]:
    """Every committed scenario of both trees."""
    return sorted(p.parent for t in TREES for p in t.glob("*/*/manifest.json"))


def fixture_files(scenario: Path) -> list[Path]:
    """Every file of a scenario, in its folders too, the manifest included."""
    return sorted(p for p in scenario.rglob("*") if p.is_file())


def _for_hand_written(folder: str) -> bool:
    """Whether scenarios nobody recorded can be in this version's folder."""
    return folder.startswith(tuple(f"{agent}-docs-" for agent in HAND_WRITTEN))


def written_by_hand(scenario: Path) -> bool:
    """Whether a scenario says that nobody recorded it, and is where that
    can be."""
    manifest = json.loads((scenario / "manifest.json").read_text())
    return manifest.get("source") == WRITTEN and _for_hand_written(scenario.parent.name)


def manifest_problems(scenario: Path) -> list[str]:
    """What a scenario's manifest does not say about where the scenario
    came from. An agent framework's manifest names its ``framework``
    instead of an ``agent``."""
    folder = scenario.parent.name
    if folder in _BEFORE_SOURCES:
        return []
    manifest = json.loads((scenario / "manifest.json").read_text())
    if "framework" in manifest and "agent" not in manifest:
        return []
    where = f"{folder}/{scenario.name}: manifest"
    out = []
    # A scenario somebody wrote ran nowhere, and must not look as if it had.
    ran = manifest.get("source") != WRITTEN
    for key in ("scenario", "agent", "version", *(("system",) if ran else ())):
        if not (isinstance(manifest.get(key), str) and manifest[key]):
            out.append(f"{where} has no {key}")
    commands = manifest.get("commands")
    if ran and not (isinstance(commands, list) and commands):
        out.append(f"{where} has no commands")
    if not ran:
        out += [
            f"{where} is {WRITTEN} and states its {key}"
            for key in ("system", "commands")
            if key in manifest
        ]
        if not _for_hand_written(folder):
            can = " or ".join(f"{agent}-docs-<date>/" for agent in sorted(HAND_WRITTEN))
            out.append(
                f"{where} is {WRITTEN}, which only a scenario under {can} can be: "
                "the rule for recorded texts asks nothing of one"
            )
    if not isinstance(manifest.get("content"), bool):
        out.append(f"{where} does not say whether content was on")
    if manifest.get("scenario") != scenario.name:
        out.append(f"{where} is for another scenario")
    if manifest.get("agent") not in AGENTS:
        out.append(f"{where} names no known agent")
    if folder != f"{manifest.get('agent')}-{manifest.get('version')}":
        out.append(f"{where} is for another agent or version")
    source = manifest.get("source")
    if source not in SOURCES:
        out.append(f"{where} has source {source!r}, not one of {list(SOURCES)}")
    else:
        out += [
            f"{where} is a {source} and does not state its {key}"
            for key in SOURCES[source]
            if not manifest.get(key)
        ]
    return out


def _command_lines(node: Any) -> Iterator[list[Any]]:
    """The words of every ``process.command_args`` attribute."""
    if isinstance(node, list):
        for child in node:
            yield from _command_lines(child)
    elif isinstance(node, dict):
        if node.get("key") == "process.command_args":
            values = (node.get("value") or {}).get("arrayValue", {}).get("values", [])
            yield [v.get("stringValue") for v in values]
        for child in node.values():
            yield from _command_lines(child)


def command_line_problems(scenario: Path) -> list[str]:
    """Every ``process.command_args`` that is not one of the manifest's
    commands. An agent that sends its command line sends whatever was typed
    there, a prompt included, whether it logs prompts or not. The manifest
    states what a recording typed, so anything else is somebody's own.

    Only JSON requests are read. A protobuf request is passed over, not
    found clean: no recording has a command line in one so far."""
    manifest = json.loads((scenario / "manifest.json").read_text())
    typed = [c[1:] for c in manifest.get("commands") or [] if isinstance(c, list)]
    out = []
    for request in manifest.get("requests", []):
        path = scenario / request["file"]
        if path.suffix != ".json" or not path.is_file():
            continue
        for words in _command_lines(json.loads(path.read_text())):
            if not any(
                words[len(words) - len(own) :] == own
                and all(_LAUNCHER.fullmatch(str(w)) for w in words[: -len(own) or None])
                for own in typed
            ):
                out.append(f"{path.name}: a command line the manifest does not state")
    return sorted(set(out))


def directory_problems(
    scenario: Path, machine: Mapping[str, str] | None = None
) -> list[str]:
    """problems() for every file of a scenario, the manifest included (it
    can hold what the provider answered), and that the manifest lists
    exactly the request files present."""
    out: list[str] = []
    manifest = json.loads((scenario / "manifest.json").read_text())
    listed = {f["file"] for key in _FILE_LISTS for f in manifest.get(key, [])}
    present = {p.relative_to(scenario).as_posix() for p in fixture_files(scenario)}
    present.discard("manifest.json")
    if listed != present:
        out.append(
            f"{scenario.name}: manifest lists {sorted(listed ^ present)} differently from the files"
        )
    for name in [*sorted(present), "manifest.json"]:
        out.extend(problems(scenario / name, machine))
    return out + command_line_problems(scenario)
