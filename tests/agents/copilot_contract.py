"""What a committed log of GitHub Copilot CLI holds, record by record, and
what the hooks of the same run may hold: the structure and usage a reader of
the log takes, the few fields a test asserts on beside them, and no text of
a session but the ones listed here.

record_copilot.py reduces a raw recording with it before anything is
written, and tests/integration/test_copilot_recordings.py holds every
committed one to it. Everything works from a list of what stays: a field
nobody listed is left out, a text nobody listed becomes a placeholder, and a
record of a type nobody listed is refused. tests/fixtures/agents/README.md
says the same in words.

Standard library only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Record = dict[str, Any]

# ----------------------------------------------------------------------------
# The texts that stay as they were. Every other one becomes a placeholder.
# ----------------------------------------------------------------------------

# More prompts than the second rotation has ever needed here.
ROTATION_PROMPTS = 30

# What the scenarios type. A prompt is what a reader of the log reports first,
# and its tests tell the runs of a session apart by it.
READ = "Read note.txt with the bash tool, then reply with its second line only."
MAIN = "main prompt"
PROMPTS = {
    READ,
    MAIN,
    "go",
    "first prompt",
    "second prompt",
    "third prompt",
    "last prompt",
    "shell prompt",
    "mcp prompt",
    *(f"prompt {n}" for n in range(1, ROTATION_PROMPTS + 1)),
}

# In the arguments of the file tools and in the file a command reads. A test
# searches for them in what a reader sends, so they stay wherever they are,
# also in the middle of a text (a diff) of which nothing else stays.
PLANTED = "planted-file-body"
PLANTED_CHANGED = f"{PLANTED}-2"
NOTE = "alpha line\nbravo line\ncharlie line\n"

# What the recorder's hooks answer. A reader has to know its own refusal when
# it comes back in the log.
REFUSED = "Flightdeck: refused for the recording"
STOPPED = "Flightdeck: this session was stopped. Do not call more tools; end your turn."

# What Copilot puts before them, the only words of its own that stay: a
# reader can know a refusal as ours only by the whole beginning of the text.
WRAPPERS = {
    "Denied by preToolUse hook:",
    "Denied by preToolUse hook (unable to ask user for confirmation):",
    "Permission denied by a PermissionRequest hook:",
}

# What a real model is asked for, and so the only words of one that stay.
ANSWER = "bravo line"

# What the stub model says and asks of the tools. The mapping of a reply and
# of each tool's arguments, whole or cut, is tested with these.
OUTER, INNER = "outer task", "inner task"
PATCH = f"*** Begin Patch\n*** Add File: made.txt\n+{PLANTED}\n*** End Patch\n"
_ANSWERS = {
    ANSWER,
    "done",
    "main done",
    "outer done",
    "answer one",
    "answer two",
    "answer three",
    "start",
    "start end",
    "## Summary\n- two prompts",
    "## Summary\n- a few prompts",
    *(f"answer {n}" for n in range(1, ROTATION_PROMPTS + 1)),
}
_ARGUMENTS = {
    # bash
    "cat note.txt",
    "sleep 1; cat note.txt",
    "touch ran.txt",
    "yes 'line of a long result' | head -n 150",
    "Read",
    "Touch",
    "Print",
    # create, edit, view, grep, glob, apply_patch
    "/home/user/project",
    "/home/user/project/made.txt",
    "/home/user/project/note.txt",
    "bravo",
    "*.txt",
    PATCH.strip(),
    # task
    OUTER,
    INNER,
    "outer",
    "inner",
    "Run outer",
    "Run inner",
    "general-purpose",
    "explore",
    "sync",
    "background",
    # the echo of an MCP server, which gives back what it got
    "hello",
    "dotted.name",
    "shared",
    "work",
    "plugged",
    "extra",
    "taken",
}
SCRIPTED = _ANSWERS | _ARGUMENTS

# ----------------------------------------------------------------------------
# The fields. A shape is VALUE, EMPTIED, a Text, a list of one shape, a dict
# of the fields that stay with the shape of each, Named (a dict whose keys are
# names, such as models) or Either.
# ----------------------------------------------------------------------------

# An id, a name, a time, a path, a number or a flag.
VALUE = "value"
# A text of which nothing stays, not even its length: a provider's opaque
# reasoning or a signature, which can hold an account's id.
EMPTIED = "emptied"


@dataclass(frozen=True)
class Text:
    """A text, by what it is; or a whole tree of a tool's arguments, whose
    keys, numbers and flags stay."""

    kind: str


@dataclass(frozen=True)
class Named:
    each: Any


@dataclass(frozen=True)
class Either:
    """A field that holds a text in one record and an object in another."""

    text: Text
    fields: Record


PROMPT = Text("prompt")
MODEL = Text("model text")
OUTPUT = Text("tool output")
COPILOT = Text("Copilot text")
ERROR = Text("error")
KINDS = tuple(t.kind for t in (PROMPT, MODEL, OUTPUT, COPILOT, ERROR))

# What a hook reads. ``hook.start`` repeats it in the log.
HOOK_PAYLOAD: Record = {
    # Which event, session, sub-agent and call.
    "hook_event_name": VALUE,
    "hookName": VALUE,
    "sessionId": VALUE,
    "timestamp": VALUE,
    "cwd": VALUE,
    "transcriptPath": VALUE,
    "agentId": VALUE,
    "agentName": VALUE,
    "agentType": VALUE,
    "parentAgentId": VALUE,
    "toolCallId": VALUE,
    # The start and the end of a session and of a turn.
    "source": VALUE,
    "reason": VALUE,
    "stopReason": VALUE,
    "stop_hook_active": VALUE,
    "initialPrompt": PROMPT,
    "prompt": PROMPT,
    "response": MODEL,
    # Tools.
    "toolName": VALUE,
    "serverName": VALUE,
    "toolArgs": MODEL,
    "toolInput": MODEL,
    "arguments": MODEL,
    "toolCalls": [{"id": VALUE, "name": VALUE, "args": MODEL}],
    "toolResult": {"resultType": VALUE, "textResultForLlm": OUTPUT},
    # Everything else a hook is told of.
    "error": Either(ERROR, {"name": VALUE, "message": ERROR}),
    "errorContext": VALUE,
    "recoverable": VALUE,
    "trigger": VALUE,
    "customInstructions": PROMPT,
    "notificationType": VALUE,
    "notification_type": VALUE,
    "title": COPILOT,
    "message": COPILOT,
}

_TOKENS: Record = {
    "inputTokens": VALUE,
    "outputTokens": VALUE,
    "cacheReadTokens": VALUE,
    "cacheWriteTokens": VALUE,
    "reasoningTokens": VALUE,
}
_CREDITS: Record = {
    "aiCreditsStatus": VALUE,
    "copilotUsage": {"totalNanoAiu": VALUE},
}
_PART: Record = {"type": VALUE, "text": MODEL}
_CONTEXT: Record = {"cwd": VALUE, "gitRoot": VALUE, "branch": VALUE}
_SUBAGENT: Record = {
    "toolCallId": VALUE,
    "agentName": VALUE,
    "agentDisplayName": MODEL,
    "interactionId": VALUE,
    "model": VALUE,
}
_SUBAGENT_DONE: Record = {
    **_SUBAGENT,
    "durationMs": VALUE,
    "totalTokens": VALUE,
    "totalToolCalls": VALUE,
}

# The ``data`` of each record that a reader of the log takes something from,
# or that a scenario is judged by.
RECORDS: dict[str, Record] = {
    "session.start": {
        "sessionId": VALUE,
        "version": VALUE,
        "copilotVersion": VALUE,
        "startTime": VALUE,
        "selectedModel": VALUE,
        "reasoningEffort": VALUE,
        "context": _CONTEXT,
    },
    "session.resume": {
        "resumeTime": VALUE,
        "eventCount": VALUE,
        "selectedModel": VALUE,
        "reasoningEffort": VALUE,
        "context": _CONTEXT,
    },
    "session.model_change": {
        "previousModel": VALUE,
        "newModel": VALUE,
        "reasoningEffort": VALUE,
        "source": VALUE,
    },
    "user.message": {
        "content": PROMPT,
        "messageId": VALUE,
        "interactionId": VALUE,
        "turnId": VALUE,
        "source": VALUE,
        "agentAuthored": VALUE,
    },
    "assistant.message": {
        "messageId": VALUE,
        "interactionId": VALUE,
        "turnId": VALUE,
        "model": VALUE,
        "apiCallId": VALUE,
        "requestId": VALUE,
        "phase": VALUE,
        "chunkIndex": VALUE,
        "chunkCount": VALUE,
        "outputTokens": VALUE,
        "content": MODEL,
        "reasoningText": MODEL,
        "reasoningOpaque": EMPTIED,
        "encryptedContent": EMPTIED,
        "reasoningBlocks": {
            "provider": VALUE,
            "blocks": [
                {
                    "type": VALUE,
                    "thinking": MODEL,
                    "summary": [_PART],
                    "content": [_PART],
                    "signature": EMPTIED,
                    "encrypted_content": EMPTIED,
                }
            ],
        },
        "toolRequests": [
            {
                "toolCallId": VALUE,
                "name": VALUE,
                "type": VALUE,
                "arguments": MODEL,
                "mcpServerName": VALUE,
                "mcpToolName": VALUE,
            }
        ],
    },
    "session.usage_record": {
        "apiCallIdFromUsageId": VALUE,
        "usage": {
            "accounting": {
                "sourceSessionId": VALUE,
                "sequence": VALUE,
                "usageId": VALUE,
            },
            "apiCallId": VALUE,
            "providerCallId": VALUE,
            "model": VALUE,
            "responseModel": VALUE,
            **_TOKENS,
            "duration": VALUE,
            "timeToFirstTokenMs": VALUE,
            "reasoningEffort": VALUE,
            "finishReason": VALUE,
            "initiator": VALUE,
            # Whose model it was, and what it cost there.
            "apiEndpoint": VALUE,
            "isByok": VALUE,
            "byokKind": VALUE,
            "modelProvider": VALUE,
            "providerType": VALUE,
            **_CREDITS,
        },
    },
    "tool.execution_start": {
        "toolCallId": VALUE,
        "toolName": VALUE,
        "arguments": MODEL,
        "mcpServerName": VALUE,
        "mcpToolName": VALUE,
        "mcpConfigServerName": VALUE,
        "mcpConfigSource": VALUE,
        "mcpTransport": VALUE,
        "model": VALUE,
        "turnId": VALUE,
    },
    "tool.execution_complete": {
        "toolCallId": VALUE,
        "success": VALUE,
        "result": {"content": OUTPUT, "detailedContent": OUTPUT},
        "error": {"code": VALUE, "message": ERROR},
        "shellExecution": {"exitCode": VALUE},
        "interactionId": VALUE,
        "model": VALUE,
        "turnId": VALUE,
    },
    "subagent.started": {
        **_SUBAGENT,
        "parentId": VALUE,
        "agentType": VALUE,
        "agentDescription": MODEL,
        "executionMode": VALUE,
    },
    "subagent.completed": {**_SUBAGENT_DONE, "cancelled": VALUE},
    "subagent.failed": {**_SUBAGENT_DONE, "error": ERROR},
    "session.compaction_start": {
        "compactionAttemptId": VALUE,
        "trigger": VALUE,
        "model": VALUE,
        "currentTokens": VALUE,
    },
    "session.compaction_complete": {
        "compactionAttemptId": VALUE,
        "trigger": VALUE,
        "success": VALUE,
        "outcome": VALUE,
        "failureReason": VALUE,
        "error": ERROR,
        "customInstructions": PROMPT,
        "summaryContent": MODEL,
        "preCompactionTokens": VALUE,
        "postCompactionTokens": VALUE,
        "compactionTokensUsed": {
            "model": VALUE,
            "requestCount": VALUE,
            "duration": VALUE,
            **_TOKENS,
            **_CREDITS,
        },
    },
    "session.error": {
        "errorType": VALUE,
        "errorCode": VALUE,
        "providerErrorType": VALUE,
        "providerErrorCode": VALUE,
        "statusCode": VALUE,
        "message": COPILOT,
        "turnId": VALUE,
    },
    "session.shutdown": {
        "shutdownType": VALUE,
        "errorReason": ERROR,
        "modelMetrics": Named(
            {
                "requests": {"count": VALUE},
                "usage": _TOKENS,
                "totalNanoAiu": VALUE,
            }
        ),
        "totalNanoAiu": VALUE,
    },
    "session.journal_link": {
        "previousFile": VALUE,
        "sessionId": VALUE,
        "version": VALUE,
    },
    "session.info": {"infoType": VALUE},
    "abort": {"reason": VALUE},
    "permission.completed": {
        "requestId": VALUE,
        "toolCallId": VALUE,
        "result": {"kind": VALUE, "interrupt": VALUE},
    },
    # A reader takes nothing from these two. They stay because the first
    # repeats prompts and arguments, which must not get out that way either.
    "hook.start": {
        "hookInvocationId": VALUE,
        "hookType": VALUE,
        "input": HOOK_PAYLOAD,
    },
    "hook.end": {"hookInvocationId": VALUE, "hookType": VALUE, "success": VALUE},
}

# The other records that a recorded log had. Each is there with its place in
# the log and nothing else, ``omitted``: a reader has to pass over them, and
# the counts of a manifest include them.
CUT_DOWN = {
    "assistant.turn_end",
    "assistant.turn_start",
    "instruction.update",
    "permission.requested",
    "session.context_changed",
    "session.fusion_change_checkpoint",
    "session.tool_baseline",
    "session.usage_checkpoint",
    "subagent.configured",
    "subagent.selected",
    "system.message",
    "system.notification",
}

# What every record has around its ``data``.
ENVELOPE: Record = {
    "id": VALUE,
    "timestamp": VALUE,
    "parentId": VALUE,
    "type": VALUE,
    "agentId": VALUE,
    "occurredAt": VALUE,
    "checkpoint": VALUE,
}

# A manifest is the recorder's own words but for one thing: the lines that
# Copilot drew when it asked for a permission.
SCREEN = [COPILOT]

# ----------------------------------------------------------------------------
# Reducing
# ----------------------------------------------------------------------------

STUB = "stub model"
# One word, a path, an id or a time: longer than the longest path recorded
# (84), shorter than what recorder.py takes for a provider's blob (120).
_VALUE_TEXT = re.compile(r"[\w.:/<>+-]{1,119}")
# An argument's name, not a text used as a key.
_FIELD_NAME = re.compile(r"[A-Za-z_][\w-]{0,63}")
PLACEHOLDER = re.compile(rf"\[(?:{'|'.join(KINDS)}): \d+ characters\]")
_ALWAYS = PROMPTS | {PLANTED, PLANTED_CHANGED, NOTE.strip(), REFUSED, STOPPED}
# The ones that stay in the middle of a text, the longest first.
_INSIDE = re.compile(
    "|".join(
        re.escape(t)
        for t in sorted(
            (PLANTED, PLANTED_CHANGED, NOTE.strip(), REFUSED, STOPPED),
            key=len,
            reverse=True,
        )
    )
)
_NOTHING = object()


class UnknownRecordError(ValueError):
    """A record of a type that is in neither list above."""


@dataclass(frozen=True)
class Reducer:
    """Leaves of a recording what the lists above keep. ``scripted`` says
    that the stub model spoke in it. Of a real model only ``ANSWER`` stays,
    also when it happens to use the stub's words."""

    scripted: bool

    def record(self, record: Record) -> Record:
        """A record of the log."""
        kind = record["type"]
        if kind not in RECORDS and kind not in CUT_DOWN:
            raise UnknownRecordError(
                f"the log has a record {kind!r}; add it to RECORDS or CUT_DOWN "
                "of tests/agents/copilot_contract.py"
            )
        out: Record = self._reduced(record, ENVELOPE)
        if kind in CUT_DOWN:
            return {**out, "omitted": True, "data": {}}
        return {**out, "data": self._reduced(record["data"], RECORDS[kind])}

    def hook(self, payload: Record) -> Record:
        """What a hook read."""
        out: Record = self._reduced(payload, HOOK_PAYLOAD)
        return out

    def screen(self, lines: list[str]) -> list[str]:
        out: list[str] = self._reduced(lines, SCREEN)
        return out

    def _reduced(self, value: Any, shape: Any) -> Any:
        if value is None:
            return None
        if isinstance(shape, Either):
            shape = shape.fields if isinstance(value, dict) else shape.text
        if isinstance(shape, Text):
            return self._texts(value, shape.kind)
        if shape == EMPTIED:
            return ""
        if shape == VALUE:
            if isinstance(value, (dict, list)):
                return _NOTHING
            if isinstance(value, str) and value and not _VALUE_TEXT.fullmatch(value):
                return self._text(value, COPILOT.kind)
            return value
        if isinstance(shape, list):
            if not isinstance(value, list):
                return _NOTHING
            items = (self._reduced(v, shape[0]) for v in value)
            return [v for v in items if v is not _NOTHING]
        if not isinstance(value, dict):
            return _NOTHING
        if isinstance(shape, Named):
            shape = {k: shape.each for k in value if _VALUE_TEXT.fullmatch(k)}
        kept = {k: self._reduced(v, shape[k]) for k, v in value.items() if k in shape}
        return {k: v for k, v in kept.items() if v is not _NOTHING}

    def _texts(self, node: Any, kind: str) -> Any:
        if isinstance(node, str):
            return self._text(node, kind)
        if isinstance(node, list):
            return [self._texts(v, kind) for v in node]
        if isinstance(node, dict):
            return {
                k if _FIELD_NAME.fullmatch(k) else self._text(k, kind): self._texts(
                    v, kind
                )
                for k, v in node.items()
            }
        return node

    def _text(self, text: str, kind: str) -> str:
        """``text`` without what is not listed: a placeholder says what was
        there and how long it was. The white space around it stays."""
        bare = text.strip()
        real = kind == MODEL.kind and not self.scripted
        listed = {ANSWER} if real else _ALWAYS | (SCRIPTED if self.scripted else set())
        if bare in listed:
            return text
        if real:
            return _replaced(text, kind)
        out, end = "", 0
        for match in _INSIDE.finditer(text):
            out += _replaced(text[end : match.start()], kind) + match[0]
            end = match.end()
        return out + _replaced(text[end:], kind)


def _replaced(text: str, kind: str) -> str:
    bare = text.strip()
    if not bare or bare in WRAPPERS or PLACEHOLDER.fullmatch(bare):
        return text
    before, after = text.split(bare, 1)
    return f"{before}[{kind}: {len(bare)} characters]{after}"


# ----------------------------------------------------------------------------
# Checking
# ----------------------------------------------------------------------------


def _differences(value: Any, reduced: Any, path: str) -> Iterator[str]:
    """Where ``value`` holds what ``reduced`` does not."""
    if isinstance(value, dict) and isinstance(reduced, dict):
        for key, item in value.items():
            if key in reduced:
                yield from _differences(item, reduced[key], f"{path}.{key}")
            else:
                yield f"{path}.{key}"
        yield from (f"{path} has no {k}" for k in reduced if k not in value)
    elif isinstance(value, list) and isinstance(reduced, list):
        if len(value) != len(reduced):
            yield path
        for n, (item, other) in enumerate(zip(value, reduced, strict=False)):
            yield from _differences(item, other, f"{path}[{n}]")
    elif type(value) is not type(reduced) or value != reduced:
        yield path


def outside_contract(scenario: Path) -> list[str]:
    """What a committed scenario holds beside the lists above: the file, the
    line and the field, never the text."""
    manifest = json.loads((scenario / "manifest.json").read_text())
    reducer = Reducer(scripted=manifest["provider"] == STUB)
    out: list[str] = []
    for path in sorted(p for p in scenario.rglob("*") if p.is_file()):
        name = path.relative_to(scenario).as_posix()
        if name == "manifest.json":
            for n, run in enumerate(manifest["runs"]):
                lines = run.get("question", [])
                where = f"{name}: runs[{n}].question"
                out += _differences(lines, reducer.screen(lines), where)
        elif re.fullmatch(r"hooks/[\w-]+\.json", name):
            payload = json.loads(path.read_text())
            out += _differences(payload, reducer.hook(payload), f"{name}: ")
        elif re.fullmatch(r"session-state/[\w-]+/events(\.\d+)?\.jsonl", name):
            for n, line in enumerate(path.read_text().splitlines(), 1):
                record = json.loads(line)
                where = f"{name}:{n}: "
                try:
                    out += _differences(record, reducer.record(record), where)
                except UnknownRecordError:
                    out.append(f"{where}a record type that is not listed")
        else:
            out.append(f"{name}: a file of no known kind")
    return out
