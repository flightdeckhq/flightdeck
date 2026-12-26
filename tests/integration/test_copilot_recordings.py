"""The recordings of GitHub Copilot's session log still show what their
scenarios say, hold what a reader of that log relies on, and hold nothing of
a session beside what tests/agents/copilot_contract.py lists.

tests/fixtures/agents/copilot-<version>/, written by
tests/agents/record_copilot.py. No model and no network.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ..agents import copilot_contract as contract

pytest.importorskip("opentelemetry.proto")

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "agents"
NEWEST, OLDEST = (FIXTURES / f"copilot-{v}" for v in ("1.0.129", "1.0.116"))
SCENARIOS = [p for v in (NEWEST, OLDEST) for p in sorted(v.iterdir())]
# The recorder writes any other version beside these two. What a recording
# may hold is asked of every one that is there.
RECORDINGS = sorted(FIXTURES.glob("copilot-*/*"))
TIMEOUT_SECS = 90.0

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the sandbox runs on Linux and macOS"
)

# What every scenario says of its own recording and of an empty run, and
# whether the manifest's counts are the log's. In a process of its own:
# ``agents`` is another package where the OpenAI Agents SDK is installed.
JUDGE = """
import json, sys
from pathlib import Path
import record_copilot as r
folder = Path(sys.argv[1])
version = folder.name.removeprefix("copilot-")
said = {}
for s in (s for s in r.SCENARIOS if not s.otlp and version in s.versions):
    seen = r.load(folder / s.name)
    m = json.loads((folder / s.name / "manifest.json").read_text())
    try:
        empty = s.expect(r.Seen({}, [], [{} for _ in m["runs"]]))
    except (ValueError, IndexError) as error:
        empty = repr(error)
    said[s.name] = [s.expect(seen), empty, s.about == m["about"], r.token_totals(seen) == m["tokens"]]
print(json.dumps(said))
"""


@pytest.mark.parametrize("folder", (NEWEST, OLDEST), ids=lambda p: p.name)
def test_every_recording_still_shows_its_scenario(folder: Path) -> None:
    ran = subprocess.run(
        [sys.executable, "-c", JUDGE, str(folder)],
        cwd=ROOT / "tests" / "agents",
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECS,
    )
    assert ran.returncode == 0, ran.stderr
    said = json.loads(ran.stdout)
    assert {p.name for p in folder.iterdir()} == said.keys()
    for name, (full, empty, same_about, same_counts) in said.items():
        assert full == "", name
        assert empty != "", f"{name} is satisfied by a run without records"
        assert same_about, f"{name}: the manifest describes another recording"
        assert same_counts, name


def _files(scenario: Path) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The records of each file of each session."""
    return {
        (path.parent.name, path.name): [
            json.loads(line) for line in path.read_text().splitlines()
        ]
        for path in sorted(scenario.glob("session-state/*/*.jsonl"))
    }


def _records(scenario: Path, kind: str) -> Iterator[tuple[str, dict[str, Any]]]:
    for (session, _), records in _files(scenario).items():
        for record in records:
            if record["type"] == kind:
                yield session, record


# What a reader of the log takes from each record.
NEEDED = {
    "session.start": {"sessionId", "copilotVersion", "startTime", "context"},
    "user.message": {"content", "interactionId"},
    "assistant.message": {"messageId", "content", "apiCallId", "interactionId"},
    "tool.execution_start": {"toolCallId", "toolName", "arguments"},
    "tool.execution_complete": {"toolCallId", "success"},
    "subagent.started": {"toolCallId", "agentName"},
    "session.shutdown": {"shutdownType", "modelMetrics"},
    "session.journal_link": {"previousFile"},
    "session.compaction_complete": {"success", "trigger", "compactionTokensUsed"},
    "session.error": {"errorType", "message", "statusCode"},
}
USAGE = {
    "accounting",
    "model",
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
    "reasoningTokens",
    "duration",
    "timeToFirstTokenMs",
    "finishReason",
}


@pytest.mark.parametrize(
    "scenario", SCENARIOS, ids=lambda p: f"{p.parent.name}-{p.name}"
)
def test_every_record_has_what_a_reader_needs(scenario: Path) -> None:
    for records in _files(scenario).values():
        for record in records:
            assert {"id", "timestamp", "parentId", "type", "data"} <= record.keys()
            data, kind = record["data"], record["type"]
            if record.get("checkpoint") or record.get("omitted"):
                continue
            # Copilot itself asks for the result of a sub-agent that is done,
            # in a message no model wrote.
            if kind == "assistant.message" and "model" not in data:
                continue
            assert NEEDED.get(kind, set()) <= data.keys(), kind
            if kind == "session.usage_record":
                assert USAGE <= data["usage"].keys()
                # On a provider of one's own nothing says so.
                assert not {"isByok", "providerType"} & data["usage"].keys()


def test_a_usage_record_has_one_identity_wherever_it_is_copied() -> None:
    """A fork repeats the records of the session it came from under their
    old identity. A sub-agent numbers its calls under an id of its own,
    which is neither the log's nor its ``agentId``."""

    def identity(record: dict[str, Any]) -> tuple[str, int]:
        accounting = record["data"]["usage"]["accounting"]
        return accounting["sourceSessionId"], accounting["sequence"]

    found: dict[str, list[tuple[str, int]]] = {}
    for session, record in _records(NEWEST / "terminal-fork", "session.usage_record"):
        found.setdefault(session, []).append(identity(record))
    [new, old] = sorted(found.values(), key=len, reverse=True)
    assert new[:2] == old
    assert new[2][0] not in {source for source, _ in old}

    for session, record in _records(
        NEWEST / "subagents-nested", "session.usage_record"
    ):
        source = identity(record)[0]
        assert (source == session) == ("agentId" not in record)
        assert source != record.get("agentId")


def test_a_rotated_log_is_read_through_its_archives() -> None:
    """A new log links to the archive before it and begins with copies. A
    copy can have an id of its own and less in it than the original, so a
    reader skips them by their mark and not by an id it knows."""
    files = {
        name: records
        for (_, name), records in _files(NEWEST / "terminal-rotation").items()
    }
    names = ["events.1.jsonl", "events.2.jsonl", "events.jsonl"]
    assert sorted(files) == names
    for archive, head in zip(names, names[1:], strict=False):
        first, *rest = files[head]
        assert first["type"] == "session.journal_link"
        assert first["data"]["previousFile"] == archive
        marks = [bool(r.get("checkpoint")) for r in rest]
        assert marks == sorted(marks, reverse=True) and marks[0]
    written = [r["id"] for n in names for r in files[n] if not r.get("checkpoint")]
    copied = [r for n in names for r in files[n] if r.get("checkpoint")]
    assert len(written) == len(set(written))
    renamed = {r["type"] for r in copied if r["id"] not in set(written)}
    # One reads as an end of the session, which it is not.
    assert {"session.shutdown", "user.message"} <= renamed
    assert "session.usage_record" not in {r["type"] for r in copied}
    sequences = [
        r["data"]["usage"]["accounting"]["sequence"]
        for name in names
        for r in files[name]
        if r["type"] == "session.usage_record"
    ]
    assert sequences == list(range(1, len(sequences) + 1))


def test_the_tokens_of_a_compaction_are_beside_the_usage_records() -> None:
    [(_, done)] = _records(NEWEST / "terminal-compact", "session.compaction_complete")
    used = done["data"]["compactionTokensUsed"]
    assert (used["inputTokens"], used["outputTokens"], used["requestCount"]) == (
        100,
        7,
        1,
    )
    manifest = json.loads((NEWEST / "terminal-compact/manifest.json").read_text())
    [tokens] = manifest["tokens"].values()
    assert manifest["runs"][0]["model_requests"] == 4
    assert tokens["usage_records"]["calls"] == tokens["shutdown"]["calls"] == 3


def test_a_provider_s_cache_is_in_the_input() -> None:
    first, second = (
        r["data"]["usage"]
        for _, r in _records(NEWEST / "shell-tool-anthropic", "session.usage_record")
    )
    assert 0 < first["cacheWriteTokens"] <= first["inputTokens"]
    assert second["cacheReadTokens"] == first["cacheWriteTokens"]
    assert (
        second["cacheReadTokens"] + second["cacheWriteTokens"] <= second["inputTokens"]
    )


def test_the_file_tools_carry_file_bodies() -> None:
    """The arguments a reader must never send on, and the patch tool's one
    argument, which is a text; the log repeats both in its hook records."""
    calls = {
        r["data"]["toolName"]: r["data"]["arguments"]
        for name in ("file-tools", "apply-patch")
        for _, r in _records(NEWEST / name, "tool.execution_start")
    }
    assert set(calls["create"]) == {"path", "file_text"}
    assert set(calls["edit"]) == {"path", "old_str", "new_str"}
    assert set(calls["grep"]) == {"pattern", "paths"}
    assert isinstance(calls["apply_patch"], str)
    for name, kind in (("file-tools", "hook.start"), ("apply-patch", "hook.start")):
        text = json.dumps([r for _, r in _records(NEWEST / name, kind)])
        assert "planted-file-body" in text


# -- what a recording may hold -------------------------------------------------


def test_every_committed_recording_is_held_to_the_contract() -> None:
    assert set(SCENARIOS) <= set(RECORDINGS)
    assert {NEWEST, OLDEST} <= {p.parent for p in RECORDINGS}


@pytest.mark.parametrize(
    "scenario", RECORDINGS, ids=lambda p: f"{p.parent.name}-{p.name}"
)
def test_a_recording_holds_only_what_the_contract_lists(scenario: Path) -> None:
    assert contract.outside_contract(scenario) == []


def _strings(
    node: Any, path: str = "", keys: bool = False
) -> Iterator[tuple[str, str]]:
    """Every text with the path of its field, and with ``keys`` the keys of
    every object too."""
    if isinstance(node, dict):
        for key, value in node.items():
            if keys:
                yield path, key
            yield from _strings(value, f"{path}.{key}", keys)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value, path, keys)
    elif isinstance(node, str):
        yield path, node


def test_every_text_is_a_placeholder_or_listed() -> None:
    """The same without the reducer, which could keep too much and find its
    own work right: with the listed texts and the placeholders taken out, no
    text of more than one word is left."""
    listed = {
        *contract.PROMPTS,
        *contract.SCRIPTED,
        *contract.WRAPPERS,
        contract.PLANTED,
        contract.PLANTED_CHANGED,
        contract.NOTE.strip(),
        contract.REFUSED,
        contract.STOPPED,
    }
    known = "|".join(map(re.escape, sorted(listed, key=len, reverse=True)))
    taken_out = re.compile(rf"{known}|\[[a-zA-Z ]+: \d+ characters\]")
    unknown = set()
    for scenario in RECORDINGS:
        docs = [json.loads(p.read_text()) for p in scenario.glob("hooks/*.json")]
        docs += [r for records in _files(scenario).values() for r in records]
        for path, text in _strings(docs, keys=True):
            if re.search(r"\s", text) and taken_out.sub("", text).strip():
                unknown.add((scenario.name, path, len(text)))
    # The text itself is not to be in a log of CI.
    assert not unknown


def test_a_real_model_s_words_are_in_no_recording() -> None:
    fields = re.compile(r"content|reasoning\w*|arguments|toolArgs|toolInput|args")
    checked = 0
    for scenario in RECORDINGS:
        manifest = json.loads((scenario / "manifest.json").read_text())
        if manifest["provider"] == contract.STUB:
            continue
        said = [m["data"] for _, m in _records(scenario, "assistant.message")]
        said += [m["data"] for _, m in _records(scenario, "tool.execution_start")]
        said += [m["data"] for _, m in _records(scenario, "hook.start")]
        said += [json.loads(p.read_text()) for p in scenario.glob("hooks/*.json")]
        for path, text in _strings(said):
            if not any(fields.fullmatch(p) for p in path.split(".")):
                continue
            if path.endswith((".type", ".provider")):
                continue
            assert text in ("", contract.ANSWER) or contract.PLACEHOLDER.fullmatch(
                text
            ), (scenario.name, path)
            checked += 1
    assert checked


def _in_log(change: Callable[[dict[str, Any]], Any], kind: str) -> Callable[..., None]:
    """Change the first record of a type."""

    def edit(scenario: Path) -> None:
        [log] = scenario.glob("session-state/*/events.jsonl")
        records = [json.loads(line) for line in log.read_text().splitlines()]
        change(next(r for r in records if r["type"] == kind))
        log.write_text("".join(json.dumps(r) + "\n" for r in records))

    return edit


def _in_file(name: str, change: Callable[[dict[str, Any]], Any]) -> Callable[..., None]:
    def edit(scenario: Path) -> None:
        [path] = scenario.glob(name)
        doc = json.loads(path.read_text())
        change(doc)
        path.write_text(json.dumps(doc))

    return edit


WORDS = "words that nobody listed"


@pytest.mark.parametrize(
    ("edit", "says"),
    [
        (
            _in_log(lambda r: r.update(type="a.new_one"), "session.start"),
            "a record type",
        ),
        (_in_log(lambda r: r.update(more=1), "user.message"), ": .more"),
        (_in_log(lambda r: r["data"].update(more=1), "user.message"), ": .data.more"),
        (
            _in_log(lambda r: r["data"].update(content=WORDS), "user.message"),
            ": .data.content",
        ),
        (
            _in_log(lambda r: r["data"].update(content=WORDS), "assistant.message"),
            ": .data.content",
        ),
        (
            _in_log(lambda r: r["data"].update(content=WORDS), "system.message"),
            ": .data.content",
        ),
        (
            _in_log(lambda r: r.pop("omitted"), "system.message"),
            "has no omitted",
        ),
        (
            _in_log(lambda r: r["data"].update(turnId=WORDS), "assistant.message"),
            ": .data.turnId",
        ),
        (
            _in_log(
                lambda r: r["data"].update(reasoningOpaque="c2ln"), "assistant.message"
            ),
            ": .data.reasoningOpaque",
        ),
        (
            _in_log(
                lambda r: r["data"]["input"].update(prompt=f"{WORDS} main prompt"),
                "hook.start",
            ),
            ": .data.input.prompt",
        ),
        (
            _in_file("hooks/02-*.json", lambda h: h.update(transformedPrompt="go")),
            "hooks/02-userPromptSubmitted.json: .transformedPrompt",
        ),
        (
            _in_file("hooks/02-*.json", lambda h: h.update(prompt=WORDS)),
            "hooks/02-userPromptSubmitted.json: .prompt",
        ),
        (
            _in_file("manifest.json", lambda m: m["runs"][0].update(question=[WORDS])),
            "manifest.json: runs[0].question[0]",
        ),
        # The stub's words, had a real model said them.
        (
            _in_file("manifest.json", lambda m: m.update(provider="openai")),
            ".arguments.command",
        ),
        (lambda s: (s / "notes.txt").write_text(WORDS), "notes.txt: a file of no"),
    ],
)
def test_what_the_contract_does_not_list_is_found(
    tmp_path: Path, edit: Callable[[Path], Any], says: str
) -> None:
    scenario = tmp_path / "scenario"
    shutil.copytree(NEWEST / "shell-tool", scenario)
    assert contract.outside_contract(scenario) == []
    edit(scenario)
    found = contract.outside_contract(scenario)
    assert any(says in f for f in found), found
    assert WORDS not in "".join(found)


def _reduced(kind: str, data: dict[str, Any], scripted: bool = True) -> dict[str, Any]:
    record = {"id": "a", "timestamp": "t", "parentId": None, "type": kind, "data": data}
    out = contract.Reducer(scripted).record(record)
    # What is reduced stays as it is.
    assert contract.Reducer(scripted).record(out) == out
    reduced: dict[str, Any] = out["data"]
    return reduced


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        # Listed, whole.
        (contract.READ, contract.READ),
        (contract.PATCH, contract.PATCH),
        # The white space around a text stays, its length is without it.
        ("\n Created it\n", "\n [tool output: 10 characters]\n"),
        # A planted text and a refusal of ours stay inside another.
        (
            f"{contract.NOTE}<shellId: 0>",
            f"{contract.NOTE}[tool output: 12 characters]",
        ),
        (
            f"diff\n+{contract.PLANTED_CHANGED}\n",
            f"[tool output: 6 characters]{contract.PLANTED_CHANGED}\n",
        ),
        (
            f"Denied by preToolUse hook: {contract.REFUSED}",
            f"Denied by preToolUse hook: {contract.REFUSED}",
        ),
        (
            f"Refused by a hook: {contract.REFUSED}. Sorry",
            f"[tool output: 18 characters] {contract.REFUSED}[tool output: 7 characters]",
        ),
        (
            f"Sorry. Denied by preToolUse hook: {contract.REFUSED}",
            f"[tool output: 33 characters] {contract.REFUSED}",
        ),
        # A listed text does not carry the words beside it.
        ("cat note.txt then reply", "[tool output: 23 characters]"),
        ("", ""),
    ],
)
def test_a_text_is_kept_only_when_it_is_listed(text: str, kept: str) -> None:
    done = {"toolCallId": "c", "success": True, "result": {"content": text}}
    out = _reduced("tool.execution_complete", done)
    assert out["result"]["content"] == kept


def test_the_arguments_of_a_tool_keep_their_shape() -> None:
    given = {"command": "rm it", "n": 2, "on": True, "in": ["cat note.txt", "x y"]}
    out = _reduced("tool.execution_start", {"arguments": {**given, "a key": None}})
    assert out["arguments"] == {
        "command": "[model text: 5 characters]",
        "n": 2,
        "on": True,
        "in": ["cat note.txt", "[model text: 3 characters]"],
        "[model text: 5 characters]": None,
    }


_COUNT = {"requests": {"count": 1}}


@pytest.mark.parametrize(
    ("kind", "data", "kept"),
    [
        # An object or a list where an id, a name or a number is listed.
        ("assistant.message", {"turnId": {"a": WORDS}}, {}),
        ("assistant.message", {"turnId": [WORDS]}, {}),
        # Something else where a list is listed, and in the list.
        ("assistant.message", {"toolRequests": WORDS}, {}),
        ("assistant.message", {"toolRequests": {"name": WORDS}}, {}),
        ("assistant.message", {"toolRequests": [WORDS]}, {"toolRequests": []}),
        # Something else where an object is listed.
        ("session.usage_record", {"usage": WORDS}, {}),
        ("session.usage_record", {"usage": [{"model": WORDS}]}, {}),
        ("session.shutdown", {"modelMetrics": WORDS}, {}),
        # A key that is a text where names are listed.
        (
            "session.shutdown",
            {"modelMetrics": {WORDS: _COUNT, "gpt-5": _COUNT}},
            {"modelMetrics": {"gpt-5": _COUNT}},
        ),
    ],
)
def test_a_value_of_another_shape_is_left_out(
    kind: str, data: dict[str, Any], kept: dict[str, Any]
) -> None:
    out = _reduced(kind, data)
    assert out == kept
    assert WORDS not in json.dumps(out)


def test_a_record_nobody_listed_is_refused() -> None:
    with pytest.raises(contract.UnknownRecordError, match="session.unheard_of"):
        _reduced("session.unheard_of", {"text": WORDS})
    assert not contract.RECORDS.keys() & contract.CUT_DOWN
