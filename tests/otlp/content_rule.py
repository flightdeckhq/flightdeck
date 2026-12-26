"""What the text of a committed recording may say: one rule for the recordings
of every coding agent, in tests/fixtures and in plugin/tests/fixtures.

A recording holds the structure of what a program sent: names, ids, times,
paths, numbers and flags. Of its texts it holds

- the ones that are ours: what a scenario types, what our files, tools and
  hooks answer, and what a stub model says in place of a real one;
- of a real model only what a prompt asks it for word for word;
- the few fixed words of the program that a mapping, a plugin or a test tells
  something by.

Everything else is not in it: the program's own system prompt, what its tools
and their parameters are for, what a real model said. In the place of such a
text stands what it was and how long: ``[system prompt: 1806 characters]``.

It works from a list of what stays (``Words``, one for each agent in
recorded_words.py and copilot_contract.py), so a text nobody thought of is
left out. One word is a value and stays: ``completed`` or a path says nothing
a name does not say. Not so where a real model speaks: an answer can come one
word at a time.

A recorder reduces with ``Reducer`` before it writes, reduce_recording.py does
the same to a recording that is there, and
tests/integration/test_recorded_content.py holds every committed one to it.

Standard library only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

SYSTEM = "system prompt"
TOOL = "tool description"
PROMPT = "prompt"
MODEL = "model text"
OUTPUT = "tool output"
ERROR = "error"
IMAGE = "image data"
KINDS = (SYSTEM, TOOL, PROMPT, MODEL, OUTPUT, ERROR, IMAGE)
# Of these nothing stays but a text that is listed whole: no fixed word of the
# program in the middle, whose place would only cut the length in pieces.
_WHOLE = {SYSTEM, TOOL}

# In the place of a text whose length nobody knows any more, or of a whole
# tree. The recordings made before a placeholder said more have it too.
DROPPED = "[dropped by the recorder]"
# In the place of a provider's blob (recorder.py).
OPAQUE = "[opaque]"
# How a recorder marked a text it had cut, which is not a text nor a length.
_CUT = "[cut by the recorder]"

# One word: a name, an id, a path. The longest recorded is the path of a file
# Claude Code keeps for a session, 171 characters; a longer one is a blob.
_ONE_WORD = re.compile(r"\S{1,200}")
# The value of a field that holds a name can have more than one word: a span's
# is ``chat gpt-5.4-mini``. It is still one line, and no longer than a word.
_NAME = re.compile(r"[^\r\n]{1,200}")
_NAME_FIELDS = {"name", "eventName", "event_name"}
# A key of an object, not a text used as one.
_KEY = re.compile(r"\S*")
# What a metric's own field says of it is its documentation, like its unit.
_METRICS = {"scopeMetrics", "scope_metrics"}
# The roles under which a message is a model's, by provider, and what stands
# in a path for such a message.
_MODEL_ROLES = {"assistant", "model"}
_BY_A_MODEL = "(a model's message)"
# The fields in which a model speaks. In its others are the arguments of a tool.
_SAID = {
    "content",
    "delta",
    "last_assistant_message",
    "reasoning",
    "response",
    "text",
    "thinking",
    "title",
}
# What OTLP puts between an attribute's name and its text.
_ANY_VALUE = {"stringValue", "string_value"}
# What the text of a field is, when the agent's own list does not say. The
# outermost key that is on a list counts: what lies below a tool's input is
# the model's, whatever it is called there.
_FIELDS = {
    _BY_A_MODEL: MODEL,
    "gen_ai.system_instructions": SYSTEM,
    "gen_ai.tool.definitions": TOOL,
    "gen_ai.tool.description": TOOL,
    "gen_ai.tool.call.arguments": MODEL,
    "gen_ai.tool.call.result": OUTPUT,
    "prompt": PROMPT,
    "tool_input": MODEL,
    "tool_response": OUTPUT,
    "arguments": MODEL,
    "response": OUTPUT,
    "output": OUTPUT,
    "error": ERROR,
    "errors": ERROR,
    "error.message": ERROR,
    "exception.message": ERROR,
    "exception.stacktrace": ERROR,
    "status": ERROR,
}


@dataclass(frozen=True)
class Kept:
    """Fixed words of a program that stay wherever they stand in a text, and
    who needs them. ``pattern`` is a regular expression."""

    pattern: str
    reason: str


@dataclass(frozen=True)
class Words:
    """The texts that stay in the recordings of one program."""

    # The program's name, for a placeholder of its own words.
    program: str
    # What a scenario types, and what our files, tools and hooks answer.
    ours: frozenset[str] = frozenset()
    # Of these, what stays in the middle of another text too.
    inside: frozenset[str] = frozenset()
    # What the stub model says and asks of the tools.
    stub: frozenset[str] = frozenset()
    # What a prompt asks a real model for, word for word.
    asked: frozenset[str] = frozenset()
    kept: tuple[Kept, ...] = ()
    # Field -> what its text is, beside and before _FIELDS.
    fields: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def own(self) -> str:
        """The kind of a text of the program's that is no other kind."""
        return f"{self.program} text"

    def placeholder(self) -> re.Pattern[str]:
        kinds = "|".join(map(re.escape, (*KINDS, self.own)))
        return re.compile(
            rf"\[(?:{kinds}): \d+ characters\]|{re.escape(DROPPED)}|{re.escape(OPAQUE)}"
        )


class Reducer:
    """Leaves of a recording what the rule keeps. ``scripted`` says that the
    stub model spoke in it; of a real one only what was asked for stays, also
    when it happens to use the stub's words. ``one_word_stays`` is off for a
    caller that knows field by field where a value stands and where a text."""

    def __init__(
        self, words: Words, *, scripted: bool, one_word_stays: bool = True
    ) -> None:
        self.words = words
        self._scripted = scripted
        self._one_word_stays = one_word_stays
        self._listed = words.ours | words.asked
        if scripted:
            self._listed |= words.stub
        # The longest first: one can be the beginning of another.
        inside = sorted(words.inside, key=len, reverse=True)
        patterns = [k.pattern for k in words.kept] + [re.escape(t) for t in inside]
        # Nothing is found when nothing is listed.
        self._inside = re.compile("|".join(f"(?:{p})" for p in patterns) or r"(?!)")
        self._placeholder = words.placeholder()

    # -- a text --------------------------------------------------------------

    def text(self, text: str, kind: str, *, said: bool = False) -> str:
        """``text``, a text of ``kind``, with a placeholder for what is not
        listed. The white space around it stays. ``said`` is for a field in
        which a model speaks."""
        if text.endswith(_CUT):
            return DROPPED
        real = kind == MODEL and not self._scripted
        if text.strip() in (self.words.asked if real else self._listed):
            return text
        if real or kind in _WHOLE:
            return self._replaced(text, kind, self._one_word_stays and not said)
        out, end = "", 0
        for match in self._inside.finditer(text):
            out += self._between(text[end : match.start()], kind) + match[0]
            end = match.end()
        return out + self._between(text[end:], kind)

    def _between(self, text: str, kind: str) -> str:
        if text.strip() in self._listed:
            return text
        return self._replaced(text, kind, self._one_word_stays)

    def _replaced(self, text: str, kind: str, one_word_stays: bool) -> str:
        bare = text.strip()
        if (
            not bare
            or self._placeholder.fullmatch(bare)
            or (one_word_stays and _ONE_WORD.fullmatch(bare))
        ):
            return text
        before, after = text.split(bare, 1)
        return f"{before}[{kind}: {len(bare)} characters]{after}"

    # -- a document ----------------------------------------------------------

    def kind(self, path: tuple[str, ...]) -> str:
        """What the text of the field at ``path`` is."""
        for key in path:
            if found := self.words.fields.get(key) or _FIELDS.get(key):
                return found
        return self.words.own

    def tree(self, node: Any, path: tuple[str, ...] = ()) -> Any:
        """A JSON document, or the part of one at ``path``. An OTLP attribute
        is a field of the name it has."""
        if isinstance(node, str):
            return self.leaf(node, path)
        if isinstance(node, list):
            return [self.tree(v, path) for v in node]
        if not isinstance(node, dict):
            return node
        if isinstance(node.get("key"), str) and node.keys() == {"key", "value"}:
            return {**node, "value": self.tree(node["value"], (*path, node["key"]))}
        if node.get("role") in _MODEL_ROLES:
            path = (*path, _BY_A_MODEL)
        return {
            k if _KEY.fullmatch(k) else self.text(k, self.kind(path)): self.tree(
                v, (*path, k)
            )
            for k, v in node.items()
        }

    def leaf(self, text: str, path: tuple[str, ...]) -> str:
        """The text of the field at ``path``. One that is JSON itself is
        reduced inside and stays JSON."""
        kind = self.kind(path)
        last = next((k for k in reversed(path) if k not in _ANY_VALUE), "")
        if last in _NAME_FIELDS and kind != MODEL and _NAME.fullmatch(text):
            return text
        if last == "description" and _METRICS.intersection(path):
            return text
        if last == "bytesValue":
            # No recording has one, and nobody would see what is in it.
            return ""
        if text[:1] in ("[", "{", '"'):
            try:
                inner = json.loads(text)
            except ValueError:
                pass
            else:
                reduced = self.tree(inner, path)
                if reduced == inner:
                    return text
                return json.dumps(reduced, ensure_ascii=False, separators=(",", ":"))
        return self.text(text, kind, said=last in _SAID)


def differences(value: Any, reduced: Any, path: str = "") -> Iterator[str]:
    """Where ``value`` holds what ``reduced`` does not: the field, never the
    text."""
    if isinstance(value, dict) and isinstance(reduced, dict):
        for key, item in value.items():
            if key in reduced:
                yield from differences(item, reduced[key], f"{path}.{key}")
            else:
                # A key that is itself a text is not repeated either.
                yield f"{path}.{key if _KEY.fullmatch(key) else '(a key)'}"
        yield from (f"{path} has no {k}" for k in reduced if k not in value)
    elif isinstance(value, list) and isinstance(reduced, list):
        if len(value) != len(reduced):
            yield path
        for n, (item, other) in enumerate(zip(value, reduced, strict=False)):
            yield from differences(item, other, f"{path}[{n}]")
    elif type(value) is not type(reduced) or value != reduced:
        yield path
