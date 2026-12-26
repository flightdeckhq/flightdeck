"""What the text of every committed recording may say (tests/otlp/content_rule.py):
no coding agent's own system prompt, nothing of what its tools and their
parameters are for, no word of a real model but the answer its prompt asks for.

It asks this of every version in tests/fixtures/otlp, tests/fixtures/agents and
plugin/tests/fixtures, and shows that a text of each kind that was in one is
found when it comes back. No model and no network.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ..agents import copilot_contract
from ..otlp import content_rule as rule
from ..otlp import fixture_checks as checks
from ..otlp import recorded_words as words
from . import _otlp_proto

_otlp_proto.require()

from google.protobuf.json_format import MessageToDict, ParseDict  # noqa: E402

from ..otlp import recorder  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OTLP, AGENTS = (ROOT / "tests" / "fixtures" / t for t in ("otlp", "agents"))
PLUGIN = ROOT / "plugin" / "tests" / "fixtures"
CONTRACT = ROOT / "plugin" / "tests" / "tools" / "hook-recorder" / "contract.mjs"
# Recorded on a login, and released, before the rule was made. It is the one
# recording of a coding agent that does not follow it.
BEFORE_THE_RULE = OTLP / "claude-code-2.1.316"
VERSIONS = sorted(
    p
    for tree in (OTLP, AGENTS)
    for p in tree.iterdir()
    if p.is_dir() and p != BEFORE_THE_RULE
)
TIMEOUT_SECS = 90.0


def _manifest(scenario: Path) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads((scenario / "manifest.json").read_text())
    return manifest


def _reducer(scenario: Path) -> rule.Reducer | None:
    """What says which texts of a scenario stay; None where nothing does."""
    manifest = _manifest(scenario)
    if "framework" in manifest:
        return rule.Reducer(words.FRAMEWORK, scripted=True)
    if manifest["agent"] == "copilot":
        log = (scenario / "session-state").exists()
        kept = copilot_contract.LOG if log else copilot_contract.EXPORT
        return words.reducer_of(kept, manifest)
    if manifest["agent"] not in words.AGENTS:
        return None
    return words.reducer_of(words.AGENTS[manifest["agent"]], manifest)


def _outside(scenario: Path) -> list[str]:
    """What a scenario holds beside the texts that stay: the file and the
    field, never the text."""
    if checks.written_by_hand(scenario):
        # Nobody's program said what is in it; its author wrote it.
        return []
    reducer = _reducer(scenario)
    if reducer is None:
        return [f"{scenario}: no list in recorded_words.py says which texts stay"]
    return recorder.content_problems(scenario, reducer)


def _scenarios(version: Path) -> list[Path]:
    return sorted(p.parent for p in version.glob("*/manifest.json"))


# -- every tree ----------------------------------------------------------------


@pytest.mark.parametrize("version", VERSIONS, ids=lambda p: f"{p.parent.name}-{p.name}")
def test_a_version_holds_only_the_texts_that_stay(version: Path) -> None:
    scenarios = _scenarios(version)
    assert scenarios
    assert [f"{s.name}/{p}" for s in scenarios for p in _outside(s)] == []


def test_the_one_recording_left_out_is_older_than_the_rule() -> None:
    """Its manifests do not name their agent, as every recorder since makes
    them do, so a recording made again cannot be left out."""
    scenarios = _scenarios(BEFORE_THE_RULE)
    assert scenarios and all("agent" not in _manifest(s) for s in scenarios)


def _transcript_words() -> rule.Words:
    """The list of the Claude Code transcripts and hook payloads, read from
    the one the plugin's recorder has: every text it names, and the
    beginnings (``MARKERS``) of others."""
    source = CONTRACT.read_text()
    listed = {json.loads(t) for t in re.findall(r'"(?:[^"\\]|\\.)*"', source)}
    marked = re.findall(r"\{ pattern: /(.+)/i?(?:,| \})", source)
    assert len(listed) > 20 and len(marked) > 5
    return rule.Words(
        "Claude Code",
        ours=frozenset(listed),
        kept=(
            *(rule.Kept(f"(?i:{m})", "MARKERS") for m in marked),
            rule.Kept(r"\Atool_use \w+\Z", "how watch.mjs writes a tool's name"),
        ),
    )


def _lines(path: Path) -> list[Any]:
    return [json.loads(line) for line in path.read_text().splitlines() if line]


TRANSCRIPTS = sorted(PLUGIN.glob("claude-code-*"))


@pytest.mark.parametrize("recording", TRANSCRIPTS, ids=lambda p: p.name)
def test_a_claude_code_transcript_holds_only_the_texts_that_stay(
    recording: Path,
) -> None:
    """contract.mjs says more, field by field; plugin/tests holds them to it."""
    reducer = rule.Reducer(_transcript_words(), scripted=True)
    files = [recording] if recording.is_file() else sorted(recording.rglob("*.*"))
    found = []
    for path in (p for p in files if p.is_file()):
        whole = path.suffix == ".json"
        docs = [json.loads(path.read_text())] if whole else _lines(path)
        for n, doc in enumerate(docs, 1):
            at = f"{path.name}:{n}"
            found += [at + d for d in rule.differences(doc, reducer.tree(doc))]
    assert files and not found


EXPECTED = sorted((PLUGIN / "opencode" / "expected").glob("*.json"))
# What the plugin writes itself.
OPENCODE_EVENTS = replace(
    words.OPENCODE,
    ours=words.OPENCODE.ours
    | {
        "tool failed (OpenCode reported no error detail)",
        "/usr/bin/python3 -m playground._mcp_reference_server",
    },
    kept=(
        *words.OPENCODE.kept,
        rule.Kept(r"\AOpenCode API error:", "before a provider's error"),
    ),
)


@pytest.mark.parametrize("path", EXPECTED, ids=lambda p: p.stem)
def test_the_events_made_of_a_recording_hold_only_the_texts_that_stay(
    path: Path,
) -> None:
    version, scenario = path.stem.split("-", 1)
    manifest = _manifest(AGENTS / f"opencode-{version}" / scenario)
    reducer = words.reducer_of(OPENCODE_EVENTS, manifest)
    events = json.loads(path.read_text())
    assert not list(rule.differences(events, reducer.tree(events)))


def _strings(node: Any) -> Iterator[str]:
    """Every text and every key, also of the JSON inside a text."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            if key not in ("name", "eventName"):
                yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)
    elif isinstance(node, str):
        try:
            inner = json.loads(node)
        except ValueError:
            inner = node
        if isinstance(inner, str):
            yield inner
        else:
            yield from _strings(inner)


@pytest.mark.parametrize("version", VERSIONS, ids=lambda p: f"{p.parent.name}-{p.name}")
def test_every_text_is_a_placeholder_or_listed(version: Path) -> None:
    """The same without the reducer, which could keep too much and find its
    own work right: between the fixed words and the placeholders in a text
    is nothing of more than one word but a text that is listed."""
    unknown = set()
    for scenario in _scenarios(version):
        reducer = _reducer(scenario)
        if reducer is None or checks.written_by_hand(scenario):
            continue
        kept = reducer.words
        listed = kept.ours | kept.stub | kept.asked
        inside = map(re.escape, sorted(kept.inside, key=len, reverse=True))
        patterns = [kept.placeholder().pattern, *(k.pattern for k in kept.kept)]
        fixed = re.compile("|".join(f"(?:{p})" for p in (*patterns, *inside)))
        for path in scenario.rglob("*.*"):
            if path.name == "manifest.json":
                continue
            if path.suffix == ".pb":
                docs = [MessageToDict(recorder._export(path))]
            else:
                whole = path.suffix == ".json"
                docs = [json.loads(path.read_text())] if whole else _lines(path)
            if path.name.endswith("metrics.json") or path.name.endswith("metrics.pb"):
                # What a metric is, in its own field.
                docs = [_without_descriptions(doc) for doc in docs]
            for text in _strings(docs):
                if text.strip() in listed:
                    continue
                between = (t.strip() for t in fixed.sub("\0", text).split("\0"))
                if any(re.search(r"\s", t) and t not in listed for t in between):
                    unknown.add((scenario.name, path.name, len(text)))
    # The text itself is not to be in a log of CI.
    assert not unknown


def _without_descriptions(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            k: _without_descriptions(v) for k, v in node.items() if k != "description"
        }
    return [_without_descriptions(v) for v in node] if isinstance(node, list) else node


# -- a text that comes back ----------------------------------------------------

# In the place of a text of each kind that was in a recording. Neither is one.
OWN_WORDS = "You are an agent of a test. These words are on no list."
SAID = "I had a look at it and found two things."


def _first(node: Any, field: tuple[str, ...], text: str) -> tuple[Any, bool]:
    """``node`` with ``text`` in the first field below the keys ``field``, in
    this order, an attribute's name and the keys of the JSON in a text among
    them."""
    if isinstance(node, str):
        if not field:
            return text, True
        try:
            inner = json.loads(node)
        except ValueError:
            return node, False
        changed, done = _first(inner, field, text)
        return (json.dumps(changed), True) if done else (node, False)
    if isinstance(node, dict):
        if isinstance(node.get("key"), str) and "value" in node:
            left = field[1:] if field[:1] == (node["key"],) else field
            value, done = _first(node["value"], left, text)
            return ({**node, "value": value}, True) if done else (node, False)
        for key, value in node.items():
            changed, done = _first(
                value, field[1:] if field[:1] == (key,) else field, text
            )
            if done:
                return {**node, key: changed}, True
    if isinstance(node, list):
        for n, value in enumerate(node):
            changed, done = _first(value, field, text)
            if done:
                return [*node[:n], changed, *node[n + 1 :]], True
    return node, False


def _put(files: str, *field: str, text: str) -> Callable[[Path], None]:
    """Put a text into the first of these files that has the field."""

    def edit(scenario: Path) -> None:
        for path in sorted(scenario.glob(files)):
            if path.suffix == ".pb":
                message = recorder._export(path)
                doc, done = _first(MessageToDict(message), field, text)
                if done:
                    path.write_bytes(
                        ParseDict(doc, type(message)()).SerializeToString()
                    )
                    return
                continue
            doc, done = _first(json.loads(path.read_text()), field, text)
            if done:
                path.write_text(json.dumps(doc))
                return
        raise AssertionError(f"no file {files} has the field {field}")

    return edit


def _record(
    name: str, change: Callable[[dict[str, Any]], Any], nth: int = 0
) -> Callable[[Path], None]:
    """Change the data of a record of OpenCode's, by the name of the record."""

    def edit(scenario: Path) -> None:
        path = scenario / words.OPENCODE_RECORDS
        records = _lines(path)
        change([r for r in records if r["name"] == name][nth]["data"])
        path.write_text("".join(json.dumps(r) + "\n" for r in records))

    return edit


def _system(data: dict[str, Any]) -> None:
    data["event"]["system"][0]["text"] = OWN_WORDS


def _instructions(data: dict[str, Any]) -> None:
    preamble = {"instructions": [{"key": "core/date", "text": OWN_WORDS}]}
    data["event"]["system"][0]["metadata"] = {"experimental": preamble}


def _tool(data: dict[str, Any]) -> None:
    data["event"]["tools"]["read"] = {"description": OWN_WORDS}


def _parameter(data: dict[str, Any]) -> None:
    properties = {"path": {"type": "string", "description": OWN_WORDS}}
    data["event"]["tools"]["read"] = {"input": {"properties": properties}}


def _checkpoint(data: dict[str, Any]) -> None:
    text = f"<conversation-checkpoint>\n{OWN_WORDS}\n</conversation-checkpoint>"
    content = [{"type": "text", "text": text}]
    data["event"]["messages"] = [{"role": "user", "content": content}]


OPENCODE = "agents/opencode-2.6.7"
GEMINI = "otlp/gemini-cli-0.74.1"
CODEX = "otlp/codex-0.180.0"
CLAUDE = "otlp/claude-code-2.1.358"
COPILOT = "otlp/copilot-1.0.129"

# A kind of text -> the recording it was in, the change that brings one back
# and what the finding says.
BACK: dict[str, tuple[str, Callable[[Path], None], str]] = {
    "opencode: the prompt for a title": (
        f"{OPENCODE}/archived",
        _record("session.title", _system),
        ".data.event.system[0].text",
    ),
    "opencode: the system prompt": (
        f"{OPENCODE}/moved",
        _record("session.context", _system),
        ".data.event.system[0].text",
    ),
    "opencode: the copy of the environment preamble": (
        f"{OPENCODE}/mcp-asked",
        _record("session.context", _instructions),
        ".data.event.system[0].metadata",
    ),
    "opencode: what a tool is for": (
        f"{OPENCODE}/prompt",
        _record("session.context", _tool),
        ".data.event.tools.read.description",
    ),
    "opencode: what a parameter is for": (
        f"{OPENCODE}/prompt",
        _record("session.context", _parameter),
        ".data.event.tools.read.input",
    ),
    "opencode: the checkpoint of a compaction": (
        f"{OPENCODE}/background-compaction",
        _record("session.context", _checkpoint),
        ".data.event.messages",
    ),
    "opencode: instructions that changed": (
        f"{OPENCODE}/moved",
        _record(
            "session.instructions.updated", lambda d: d["data"].update(text=OWN_WORDS)
        ),
        ".data.data.text",
    ),
    "opencode: a sub-agent at work": (
        f"{OPENCODE}/subagent-nested",
        _record(
            "session.tool.success",
            lambda d: d["data"]["content"][0].update(
                text=d["data"]["content"][0]["text"].split(" [")[0] + f" {OWN_WORDS}"
            ),
        ),
        ".data.data.content[0].text",
    ),
    "opencode: an answer of a real model": (
        f"{OPENCODE}/subagent",
        _record("session.text.ended", lambda d: d["data"].update(text=SAID)),
        ".data.data.text",
    ),
    "opencode: an answer of a real model, one word at a time": (
        f"{OPENCODE}/subagent",
        _record("session.text.delta", lambda d: d["data"].update(delta=" things")),
        ".data.data.delta",
    ),
    "opencode: a title by a real model": (
        f"{OPENCODE}/read-file",
        _record("session.renamed", lambda d: d["data"].update(title=SAID)),
        ".data.data.title",
    ),
    "opencode: the stub's words from a real model": (
        f"{OPENCODE}/read-file",
        _record("session.renamed", lambda d: d["data"].update(title="A stub title")),
        ".data.data.title",
    ),
    "opencode 1: an answer of a real model": (
        "agents/opencode-1.19.6/read-file",
        _record(
            "message.part.updated",
            lambda d: d["properties"]["part"].update(text=SAID),
        ),
        ".data.properties.part.text",
    ),
    "gemini-cli: the system prompt in a log record": (
        f"{GEMINI}/tool-json",
        _put("*-logs.json", "gen_ai.system_instructions", text=OWN_WORDS),
        "logs.json: ",
    ),
    "gemini-cli: the beginning of the system prompt": (
        f"{GEMINI}/tool-json",
        _put(
            "*-traces.json",
            "gen_ai.system_instructions",
            text=f"{OWN_WORDS}[cut by the recorder]",
        ),
        "traces.json: ",
    ),
    "gemini-cli: the list of tools": (
        f"{GEMINI}/mcp-json",
        _put(
            "*-traces.json",
            "gen_ai.tool.definitions",
            text=json.dumps(
                [{"functionDeclarations": [{"name": "a", "description": OWN_WORDS}]}]
            ),
        ),
        "traces.json: ",
    ),
    "gemini-cli: what a tool is for": (
        f"{GEMINI}/tool-json",
        _put("*-traces.json", "gen_ai.tool.description", text=OWN_WORDS),
        "traces.json: ",
    ),
    "gemini-cli: its context before a prompt": (
        f"{GEMINI}/mcp-json",
        _put("*-logs.json", "request_text", "text", text=OWN_WORDS),
        "logs.json: ",
    ),
    "gemini-cli: the same in what a hook reads": (
        f"{GEMINI}/resume-json",
        _put(
            "hooks/*-BeforeModel.json",
            "llm_request",
            "messages",
            "content",
            text=OWN_WORDS,
        ),
        "BeforeModel.json: .llm_request.messages[0].content",
    ),
    "gemini-cli: an answer of a real model": (
        f"{GEMINI}/tool-json",
        _put("*-logs.json", "response_text", "text", text=SAID),
        "logs.json: ",
    ),
    "codex: the tools a model listed": (
        f"{CODEX}/subagent-content-protobuf",
        _put(
            "*-logs.pb",
            "output",
            text=f'Script completed\nWall time 0.1 seconds\nOutput:\n\n[{{"description":"{OWN_WORDS}"}}]',
        ),
        "logs.pb: ",
    ),
    "codex: the code of a real model": (
        f"{CODEX}/bash-no-content-protobuf",
        _put("*-logs.pb", "arguments", text="const r = await tools.a();\ntext(r);"),
        "logs.pb: ",
    ),
    "codex: an answer of a real model": (
        f"{CODEX}/bash-content-json",
        _put("hooks/*-Stop.json", "last_assistant_message", text=SAID),
        "Stop.json: .last_assistant_message",
    ),
    "claude-code: the hand-back of a sub-agent": (
        f"{CLAUDE}/auto-mode-json",
        _put(
            "017-logs.json",
            "prompt",
            text=f'<agent-message from="a8">\n[Subagent hand-back] {OWN_WORDS}',
        ),
        "017-logs.json: ",
    ),
    "claude-code: an answer of a real model": (
        f"{CLAUDE}/subagent-json",
        _put("*-logs.json", "response", text=SAID),
        "logs.json: ",
    ),
    "claude-code: a prompt a real model wrote": (
        f"{CLAUDE}/subagent-json",
        _put("*-logs.json", "tool_input", "prompt", text=SAID),
        "logs.json: ",
    ),
    "claude-code: the same over protobuf": (
        f"{CLAUDE}/bash-protobuf-gzip",
        _put("*-logs.pb", "tool_parameters", "description", text=SAID),
        "logs.pb: ",
    ),
    "copilot: the system prompt": (
        f"{COPILOT}/tool-json",
        _put("*-traces.json", "gen_ai.system_instructions", "content", text=OWN_WORDS),
        "traces.json: ",
    ),
    "copilot: what a tool is for": (
        f"{COPILOT}/tool-json",
        _put("*-traces.json", "gen_ai.tool.description", text=OWN_WORDS),
        "traces.json: ",
    ),
    "a framework: anything new": (
        "otlp/strands-agents-1.69.0/tool-latest-json",
        _put("*-traces.json", "gen_ai.output.messages", "content", text=SAID),
        "traces.json: ",
    ),
    "the errors in a manifest": (
        f"{OPENCODE}/no-route",
        _put("manifest.json", "runs", "message", text=SAID),
        "manifest.json: .runs[0].errors[0].message",
    ),
}


def _copy(source: str, to: Path) -> Path:
    """A copy of a committed scenario in ``to``, below its version's folder."""
    committed = ROOT / "tests" / "fixtures" / source
    scenario = to / committed.parent.name / committed.name
    shutil.copytree(committed, scenario)
    return scenario


@pytest.mark.parametrize("kind", BACK)
def test_a_text_that_comes_back_is_found(tmp_path: Path, kind: str) -> None:
    source, put, says = BACK[kind]
    scenario = _copy(source, tmp_path)
    assert _outside(scenario) == []
    put(scenario)
    [found] = _outside(scenario)
    assert says in found
    assert OWN_WORDS not in found and SAID not in found


def test_an_agent_without_a_list_is_found(tmp_path: Path) -> None:
    for version, stated, found in (
        ("cursor-1", {"source": "recorded", "commands": []}, True),
        ("cursor-docs-1", {"source": checks.WRITTEN}, False),
    ):
        scenario = tmp_path / version / "a"
        scenario.mkdir(parents=True)
        manifest = {"agent": "cursor", **stated}
        (scenario / "manifest.json").write_text(json.dumps(manifest))
        assert bool(_outside(scenario)) == found, stated


# -- a recording that says its author wrote it ---------------------------------


def _state(scenario: Path, **changes: Any) -> None:
    """Change the manifest; a change to None takes the key out."""
    manifest = {**_manifest(scenario), **changes}
    manifest = {k: v for k, v in manifest.items() if v is not None}
    (scenario / "manifest.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize("agent", sorted(checks.AGENTS - checks.HAND_WRITTEN))
def test_a_recording_cannot_pass_as_written_by_hand(tmp_path: Path, agent: str) -> None:
    """Nothing is asked of the texts of a scenario that nobody recorded. A
    recording that says it is one is refused, however complete its manifest
    is, and its texts are still held to the rule."""
    source, put, _ = next(BACK[k] for k in BACK if k.startswith(f"{agent}: "))
    scenario = _copy(source, tmp_path)
    where = f"{scenario.parent.name}/{scenario.name}: manifest"
    put(scenario)
    [text] = _outside(scenario)
    assert checks.manifest_problems(scenario) == []

    _state(scenario, source=checks.WRITTEN)
    assert text in _outside(scenario)
    refused = checks.manifest_problems(scenario)
    assert (
        f"{where} is a {checks.WRITTEN} and does not state its written_from" in refused
    )
    assert f"{where} is {checks.WRITTEN} and states its commands" in refused

    _state(scenario, written_from=["a page"], system=None, commands=None)
    assert text in _outside(scenario)
    [refusal] = checks.manifest_problems(scenario)
    assert refusal == (
        f"{where} is {checks.WRITTEN}, which only a scenario under cursor-docs-<date>/ "
        "can be: the rule for recorded texts asks nothing of one"
    )


def test_a_scenario_of_cursor_passes_only_as_written_by_hand(tmp_path: Path) -> None:
    """And only in the folder for these, not in that of a version of Cursor."""
    scenario = _copy("agents/cursor-docs-2026-12-26/turns", tmp_path)
    assert _outside(scenario) == []
    assert checks.manifest_problems(scenario) == []

    _state(scenario, source="recorded")
    [found] = _outside(scenario)
    assert "no list in recorded_words.py" in found
    assert any("has no commands" in p for p in checks.manifest_problems(scenario))

    moved = tmp_path / "cursor-3.9" / scenario.name
    moved.parent.mkdir()
    scenario.rename(moved)
    _state(moved, source=checks.WRITTEN, version="3.9")
    [found] = _outside(moved)
    assert "no list in recorded_words.py" in found
    [refused] = checks.manifest_problems(moved)
    assert "only a scenario under cursor-docs-<date>/ can be" in refused


# -- the reducer ---------------------------------------------------------------

SMALL = rule.Words(
    "Agent",
    ours=frozenset({"say it twice", "one line", "Flightdeck: no"}),
    inside=frozenset({"one line", "Flightdeck: no"}),
    stub=frozenset({"it is done"}),
    asked=frozenset({"two words"}),
    kept=(rule.Kept(r"\ARefused:(?= Flightdeck: )", "before ours"),),
    fields={"say": rule.MODEL},
)


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("say it twice", "say it twice"),
        ("\n say it twice\n", "\n say it twice\n"),
        # One word says no more than a name does.
        ("completed", "completed"),
        ("a text nobody listed", "[tool output: 20 characters]"),
        ("\n a text nobody listed\n", "\n [tool output: 20 characters]\n"),
        # What stands in the middle of another text stays there.
        ("1: one line, and more", "1: one line[tool output: 10 characters]"),
        ("Refused: Flightdeck: no", "Refused: Flightdeck: no"),
        ("Refused: by me", "[tool output: 14 characters]"),
        (
            "Sorry. Refused: Flightdeck: no",
            "[tool output: 15 characters] Flightdeck: no",
        ),
        # What was reduced stays as it is, also by an older recorder.
        ("[tool output: 20 characters]", "[tool output: 20 characters]"),
        ("[Agent text: 20 characters]", "[Agent text: 20 characters]"),
        ("[dropped by the recorder]", "[dropped by the recorder]"),
        # A text cut before has no length to name.
        ("the beginning of[cut by the recorder]", "[dropped by the recorder]"),
        ("[some text: 20 characters]", "[tool output: 26 characters]"),
        ("", ""),
    ],
)
def test_a_text_is_kept_only_when_it_is_listed(text: str, kept: str) -> None:
    for scripted in (True, False):
        reducer = rule.Reducer(SMALL, scripted=scripted)
        assert reducer.text(text, rule.OUTPUT) == kept
        assert reducer.text(kept, rule.OUTPUT) == kept


def test_of_a_real_model_only_what_it_was_asked_for_stays() -> None:
    """Not the stub's words, nor ours when it says them, nor ours in the
    middle of what it says."""
    stub, real = (rule.Reducer(SMALL, scripted=s) for s in (True, False))
    for text in ("two words", "it is done", "say it twice", "then one line more"):
        assert stub.text(text, rule.MODEL) == text
        said = text if text == "two words" else f"[model text: {len(text)} characters]"
        assert real.text(text, rule.MODEL) == said


def test_of_a_system_prompt_nothing_stays() -> None:
    """Also when one of our texts stands in it: it is one text, of one length."""
    reducer = rule.Reducer(SMALL, scripted=True)
    text = "Be kind. Flightdeck: no. Say one line."
    for kind in (rule.SYSTEM, rule.TOOL):
        assert reducer.text(text, kind) == f"[{kind}: {len(text)} characters]"
    assert reducer.text(text, rule.PROMPT) != f"[prompt: {len(text)} characters]"


def test_one_word_of_a_real_model_stays_only_as_an_argument() -> None:
    """An answer can come one word at a time."""
    stub, real = (rule.Reducer(SMALL, scripted=s) for s in (True, False))
    message = {"role": "assistant", "text": "things", "arguments": {"path": "a.txt"}}
    assert stub.tree(message) == message
    assert real.tree(message) == {**message, "text": "[model text: 6 characters]"}
    # An attribute's text stands one key further down.
    for key, stays in (("response", False), ("path", True)):
        given = {"say": {"attributes": [_attribute(key, "things")]}}
        assert (real.tree(given) == given) == stays


def test_what_nobody_can_read_here_is_left_out() -> None:
    """A bytes value of OTLP; the check finds it, so none is committed."""
    reducer = rule.Reducer(SMALL, scripted=True)
    given = {"key": "a", "value": {"bytesValue": "WW91IGFyZQ=="}}
    assert reducer.tree(given) == {"key": "a", "value": {"bytesValue": ""}}


def _attribute(key: str, value: Any) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": value}}


def test_a_text_is_named_by_the_field_it_stands_in() -> None:
    """The outermost field that is on a list counts, a model's message is the
    model's, and a name is a name."""
    long = "words nobody listed"
    of = {
        kind: f"[{kind}: {len(long)} characters]" for kind in (*rule.KINDS, SMALL.own)
    }
    reducer = rule.Reducer(SMALL, scripted=False)
    given = {
        "gen_ai.system_instructions": long,
        "say": {"output": long},
        "tool_response": {"input": [long, 7, None, True]},
        "messages": [
            {"role": "user", "content": long},
            {"role": "assistant", "content": long, "name": "bash"},
        ],
        "name": long,
        "a key of words": long,
        "attributes": [_attribute("prompt", long), _attribute("other", long)],
    }
    assert reducer.tree(given) == {
        "gen_ai.system_instructions": of["system prompt"],
        "say": {"output": of["model text"]},
        "tool_response": {"input": [of["tool output"], 7, None, True]},
        "messages": [
            {"role": "user", "content": of["Agent text"]},
            {"role": "assistant", "content": of["model text"], "name": "bash"},
        ],
        "name": long,
        "[Agent text: 14 characters]": of["Agent text"],
        "attributes": [
            _attribute("prompt", of["prompt"]),
            _attribute("other", of["Agent text"]),
        ],
    }


def test_the_json_in_a_text_stays_json() -> None:
    reducer = rule.Reducer(SMALL, scripted=True)
    # As it came when nothing in it is left out.
    for text in ('{"a": 1,  "b":"say it twice"}', '"say it twice"', "[1, 2]", "[not"):
        assert reducer.leaf(text, ("prompt",)) == text
    given = json.dumps([{"text": "a new text", "n": 1}, "é"], ensure_ascii=False)
    said = '[{"text":"[prompt: 10 characters]","n":1},"é"]'
    assert reducer.leaf(given, ("prompt",)) == said
    assert reducer.leaf('"a new text"', ("prompt",)) == '"[prompt: 10 characters]"'


def test_a_metric_keeps_its_description() -> None:
    reducer = rule.Reducer(SMALL, scripted=True)
    text = "Count of the sessions"
    metric = {"scopeMetrics": [{"metrics": [{"name": "n", "description": text}]}]}
    assert reducer.tree(metric) == metric
    assert reducer.tree({"tools": [{"description": text}]}) != metric


# -- before a recorder writes, and in place ------------------------------------


def _requests(text: str) -> list[dict[str, Any]]:
    """An export with ``text`` in each place of a log record, in JSON and in
    protobuf."""
    inner = json.dumps({"description": text, "command": "cat three.txt"})
    record = {
        "timeUnixNano": "1",
        "eventName": "a name of words",
        "body": {"stringValue": text},
        "attributes": [
            _attribute("arguments", inner),
            {"key": "raw", "value": {"bytesValue": "YSB0ZXh0IG9mIHdvcmRz"}},
            {
                "key": "nested",
                "value": {
                    "kvlistValue": {
                        "values": [
                            _attribute("prompt", text),
                            {
                                "key": "output",
                                "value": {
                                    "arrayValue": {"values": [{"stringValue": text}]}
                                },
                            },
                        ]
                    }
                },
            },
        ],
    }
    doc = {"resourceLogs": [{"scopeLogs": [{"logRecords": [record]}]}]}
    _, proto = recorder.SIGNALS["/v1/logs"]
    return [
        {
            "path": "/v1/logs",
            "content_type": kind,
            "content_encoding": None,
            "body": body,
        }
        for kind, body in (
            ("application/json", json.dumps(doc).encode()),
            ("application/x-protobuf", ParseDict(doc, proto()).SerializeToString()),
        )
    ]


CODEX_MANIFEST = {
    "scenario": "probe",
    "agent": "codex",
    "version": "0.180.0",
    "system": "Linux x86_64",
    "source": "recorded",
    "provider": "OpenAI",
    "content": True,
    "commands": [["codex", "exec", "a prompt of the scenario"]],
    "runs": [{"error": OWN_WORDS}],
}


def test_a_recorder_reduces_before_it_writes(tmp_path: Path) -> None:
    """In JSON and in protobuf the same, in the hooks' payloads and in the
    manifest, whose commands say what the scenario typed."""
    out = tmp_path / "codex-0.180.0" / "probe"
    hook = {"prompt": "a prompt of the scenario", "last_assistant_message": SAID}
    recorder.write_scenario(
        _requests(OWN_WORDS),
        out,
        CODEX_MANIFEST,
        lambda text: text,
        hooks=[
            {
                "event": "Stop",
                "started_unix_nano": "2",
                "body": json.dumps(hook).encode(),
            }
        ],
        reducer=words.reducer_of(words.CODEX, CODEX_MANIFEST),
    )
    n = len(OWN_WORDS)
    in_json = json.loads((out / "001-logs.json").read_text())
    assert MessageToDict(recorder._export(out / "002-logs.pb")) == in_json
    [record] = in_json["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    assert record["eventName"] == "a name of words"
    assert record["body"] == {"stringValue": f"[Codex text: {n} characters]"}
    arguments, raw, nested = (a["value"] for a in record["attributes"])
    assert raw == {"bytesValue": ""}
    assert json.loads(arguments["stringValue"]) == {
        "description": f"[model text: {n} characters]",
        "command": "cat three.txt",
    }
    assert nested["kvlistValue"]["values"] == [
        _attribute("prompt", f"[prompt: {n} characters]"),
        {
            "key": "output",
            "value": {
                "arrayValue": {
                    "values": [{"stringValue": f"[tool output: {n} characters]"}]
                }
            },
        },
    ]
    assert json.loads((out / "hooks/01-Stop.json").read_text()) == {
        "prompt": "a prompt of the scenario",
        "last_assistant_message": f"[model text: {len(SAID)} characters]",
    }
    assert _manifest(out)["runs"] == [{"error": f"[error: {n} characters]"}]
    assert _outside(out) == []


def test_nothing_of_an_agent_is_written_without_a_list(tmp_path: Path) -> None:
    out = tmp_path / "codex-0.180.0" / "probe"
    with pytest.raises(SystemExit, match="nothing says which of its texts stay"):
        recorder.write_scenario(
            _requests(OWN_WORDS), out, CODEX_MANIFEST, lambda text: text
        )
    assert not out.exists()


def _command(*folders: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "tests/otlp/reduce_recording.py", *map(str, folders)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECS,
    )


def test_a_recording_that_is_there_is_reduced_in_place(tmp_path: Path) -> None:
    """Of each format, and only the files that hold such a text; what was
    reduced becomes what is committed."""
    kinds = (
        "opencode: the prompt for a title",
        "codex: the code of a real model",
        "gemini-cli: an answer of a real model",
        "the errors in a manifest",
    )
    scenarios = {}
    for kind in kinds:
        source, put, _ = BACK[kind]
        scenarios[kind] = copy = tmp_path / source
        shutil.copytree(ROOT / "tests" / "fixtures" / source, copy)
        put(copy)
        assert _outside(copy)
    ran = _command(tmp_path)
    assert ran.returncode == 0, ran.stderr
    assert len(ran.stdout.splitlines()) == len(kinds)
    assert OWN_WORDS not in ran.stdout and SAID not in ran.stdout
    for scenario in scenarios.values():
        assert _outside(scenario) == []
        committed = ROOT / "tests" / "fixtures" / scenario.relative_to(tmp_path)
        differ = [
            p.name
            for p in scenario.rglob("*.*")
            if p.read_bytes() != (committed / p.relative_to(scenario)).read_bytes()
        ]
        # The one text has another length than the one that was there.
        assert len(differ) == 1, differ
    again = _command(tmp_path)
    assert again.stdout.count("nothing to reduce") == len(kinds)


def test_the_command_refuses_what_it_has_no_list_for(tmp_path: Path) -> None:
    ran = _command(tmp_path)
    assert ran.returncode == 2 and "no manifest.json" in ran.stderr
    scenario = tmp_path / "copilot-1" / "a"
    scenario.mkdir(parents=True)
    (scenario / "manifest.json").write_text('{"agent": "copilot"}')
    ran = _command(tmp_path)
    assert ran.returncode == 2 and "'copilot' is none of" in ran.stderr
