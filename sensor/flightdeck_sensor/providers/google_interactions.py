"""Google provider for the Interactions API (google-genai's
``client.interactions``), on the Gemini API or Vertex AI.

Reads the arguments of the SDK's ``create`` method, the ``Interaction`` it
returns and the events of its stream. Every read also takes plain dicts: a
request the caller gives as one, and the interaction a stream is assembled
into (see :class:`_StreamAccumulator`).

Tokens. Google's ``total_tokens`` sums the input, tool-use, output and
thought tokens, and an answer can leave ``total_tool_use_tokens`` out while
the total includes it (more than half the tokens of a Deep Research run).
So the total decides: the input is the total without the output and the
thoughts. Tool-use tokens are input at Google's price. The output is the
output plus the thoughts, the reasoning the thoughts, as for every Gemini
call (see :mod:`flightdeck_sensor.providers.google`).

Content. What is stored is the request body as sent and the response body
as received (see :class:`SentInteraction`), in the API's own names, never
rebuilt from the caller's arguments.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.core.types import CallDetails, TokenUsage
from flightdeck_sensor.providers._access import field as _field
from flightdeck_sensor.providers.google import (
    _CHARS_PER_TOKEN_ESTIMATE,
    _INLINE_DATA_TOKEN_ALLOWANCE,
    _MAX_DEPTH,
    _SERVICE_TIER_HEADER,
    GOOGLE,
    GoogleProvider,
    _as_json,
    _count,
    _header,
    _text,
    _warn_once,
)
from flightdeck_sensor.providers.protocol import (
    PromptContent,
    StreamAccumulator,
    ToolInvocation,
)

_log = logging.getLogger("flightdeck_sensor.providers.google_interactions")

# The class names of the SDK's sentinels for an argument left out.
_OMITTED_TYPES = frozenset({"Unset", "NotGiven", "Omit"})

# Stream events, by ``event_type``.
_COMPLETED = "interaction.completed"
_LIFECYCLE = frozenset({"interaction.created", _COMPLETED})
_STATUS_UPDATE = "interaction.status_update"
_STEP_START = "step.start"
_STEP_DELTA = "step.delta"
_STEP_STOP = "step.stop"
_ERROR = "error"

# The kinds of a ``step.delta``. A hosted tool's delta has its step's type.
_TEXT_DELTA = "text"
_ARGUMENTS_DELTA = "arguments_delta"
_SUMMARY_DELTA = "thought_summary"
_SIGNATURE_DELTA = "thought_signature"

# The statuses of an interaction that is still running: they say nothing
# about how it ended.
_RUNNING = frozenset({"in_progress", "queued"})
# The status of an interaction that failed after an HTTP 200, with the
# reasons in its ``errors``.
_FAILED = "failed"

# The steps that are calls. The first two carry the tool's own name; the
# others are tools Google hosts, named by the step's type.
_FUNCTION_CALL = "function_call"
_MCP_CALL = "mcp_server_tool_call"
_HOSTED_CALLS = frozenset(
    {
        "google_search_call",
        "url_context_call",
        "code_execution_call",
        "file_search_call",
        "google_maps_call",
        "retrieval_call",
        "tool_search_call",
        "processing_call",
    }
)

# Fields the SDK computes on an ``Interaction`` itself rather than reading
# them from the provider's answer.
_SDK_FIELDS = frozenset(
    {"continuation_ids", "output_audio", "output_image", "output_text", "output_video"}
)

# The kinds of content that carry their bytes inline, under ``data``.
_MEDIA_TYPES = frozenset({"audio", "document", "file", "image", "video"})


class SentInteraction:
    """What one ``create`` call sent and received, recorded by the
    interceptor: the response headers always, and with content capture on
    the request body as sent (the bytes, or their text) and the response
    body of a call that is not streamed, as text."""

    __slots__ = ("body", "headers", "request")

    def __init__(self) -> None:
        self.headers: Any = None
        self.request: bytes | str | None = None
        self.body: str | None = None


def _argument(request_kwargs: dict[str, Any], name: str) -> Any:
    """A field of the request, from either form ``create`` takes: a keyword
    argument, or a field of the ``body`` of its ``request`` argument. The
    keyword wins: the SDK reads none beside a ``request``, so one that is
    there is the model a policy swapped in."""
    value = request_kwargs.get(name)
    if value is None or type(value).__name__ in _OMITTED_TYPES:
        value = _field(_field(request_kwargs.get("request"), "body"), name)
    return None if type(value).__name__ in _OMITTED_TYPES else value


def _measure(value: Any, depth: int = 0) -> tuple[int, int]:
    """The characters of a request value, and how many inline media
    payloads it holds. A payload (``data`` of an image, audio, video,
    document or file content: base64 text, bytes, a path or an open file)
    is counted, never read."""
    if value is None or depth >= _MAX_DEPTH:
        return 0, 0
    if isinstance(value, (str, bytes)):
        return len(value), 0
    if isinstance(value, dict):
        fields = dict_copy(value)
    elif isinstance(value, (list, tuple)):
        parts = [_measure(item, depth + 1) for item in value]
        return sum(c for c, _ in parts), sum(p for _, p in parts)
    elif hasattr(type(value), "model_fields"):
        # An SDK model iterates over its (name, value) pairs.
        fields = {name: item for name, item in value if item is not None}
    else:
        return len(str(value)), 0
    chars = payloads = 0
    # In a tool's schema ``type`` can be a list or a dict, which no set takes.
    media = "mime_type" in fields or _text(fields.get("type")) in _MEDIA_TYPES
    for name, item in fields.items():
        if name == "data" and media and item is not None:
            payloads += 1
            continue
        item_chars, item_payloads = _measure(item, depth + 1)
        chars += len(str(name)) + item_chars
        payloads += item_payloads
    return chars, payloads


def _named_counts(usage: Any) -> tuple[int, int, int, int | None, int]:
    """Input, tool use, output, thoughts and cached tokens of a ``Usage``;
    a missing count is zero, except the thoughts'."""
    return (
        _count(_field(usage, "total_input_tokens")) or 0,
        _count(_field(usage, "total_tool_use_tokens")) or 0,
        _count(_field(usage, "total_output_tokens")) or 0,
        _count(_field(usage, "total_thought_tokens")),
        _count(_field(usage, "total_cached_tokens")) or 0,
    )


def _usage(usage: Any, *, running: bool = False) -> TokenUsage | None:
    """The token counts of a ``Usage``, or ``None`` when it reports none
    (see the module docstring). A ``running`` count, which a stream reports
    before its end, is read by its named fields only: its total can hold
    tokens that only the final count names, and since the guard keeps the
    larger of each count, tokens taken as input here and named as thoughts
    there would be counted twice."""
    if usage is None:
        return None
    named_input, tool_use, output, thoughts, cached = _named_counts(usage)
    output_tokens = output + (thoughts or 0)
    total = None if running else _count(_field(usage, "total_tokens"))
    input_tokens = max(total - output_tokens, named_input) if total else named_input + tool_use
    if input_tokens == 0 and output_tokens == 0:
        return None
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        # A share that does not fit in its total (a malformed report) is
        # left out rather than failing the event's subset check.
        cache_read_tokens=cached if cached <= input_tokens else 0,
        reasoning_tokens=thoughts,
    )


def _event_type(event: Any) -> str | None:
    return _text(_field(event, "event_type"))


def _status(interaction: Any) -> str | None:
    return _text(_field(interaction, "status"))


def _received(value: Any) -> dict[str, Any]:
    """An SDK object as the provider sent it, as far as the SDK keeps it:
    its JSON dump of the fields that were set, by the API's names, an
    object of a kind the SDK does not know included. ``{}`` for anything
    that is not an SDK object or a dict."""
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        return {}
    dumped = dump(mode="json", by_alias=True, exclude_unset=True, warnings=False)
    return dumped if isinstance(dumped, dict) else {}


def _call_of(step: Any) -> ToolInvocation | None:
    """The tool call a step is, or ``None`` for every other step."""
    kind = _text(_field(step, "type"))
    server = None
    if kind in (_FUNCTION_CALL, _MCP_CALL):
        name = _text(_field(step, "name"))
        if kind == _MCP_CALL:
            server = _text(_field(step, "server_name"))
    else:
        name = kind if kind in _HOSTED_CALLS else None
    if name is None:
        return None
    arguments = _as_json(_field(step, "arguments"))
    return ToolInvocation(
        name=name,
        tool_input=arguments if isinstance(arguments, dict) else {},
        tool_id=_text(_field(step, "id")),
        server_name=server,
    )


def _only(value: Any, *names: str) -> dict[str, Any]:
    return {name: _field(value, name) for name in names}


def _without_content(interaction: Any) -> Any:
    """What the report of an interaction reads of it when content is not
    captured: its status, model, tier and counts, the codes of its errors
    and the names of its calls. An answer about a background run repeats
    the request's ``input`` among its steps."""
    return SimpleNamespace(
        **_only(interaction, "status", "model", "service_tier", "usage"),
        errors=[_only(error, "code") for error in _field(interaction, "errors") or ()],
        steps=[
            _only(step, "type", "id", "name", "server_name")
            for step in _field(interaction, "steps") or ()
            if _call_of(step) is not None
        ],
    )


def _add_text(content: list[Any], delta: dict[str, Any]) -> None:
    """Add a streamed text to a step's content: joined to the text before
    it, unless either carries more than text."""
    last = content[-1] if content else None
    if (
        isinstance(last, dict)
        and set(last) == set(delta) == {"type", "text"}
        and last["type"] == delta["type"]
        and isinstance(last["text"], str)
        and isinstance(delta["text"], str)
    ):
        # A new entry: the one before can be the start event's own.
        content[-1] = {**last, "text": last["text"] + delta["text"]}
    else:
        content.append(dict(delta))


def _merge(step: dict[str, Any], delta: dict[str, Any]) -> None:
    """Fold a delta of the step's own type into it (a hosted tool's call or
    result, which starts empty and arrives in deltas): a list is extended,
    any other value replaces the one before."""
    for name, value in dict_copy(delta).items():
        before = step.get(name)
        if isinstance(before, list) and isinstance(value, list):
            step[name] = [*before, *value]
        else:
            step[name] = value


class _Step:
    """One step of a streamed interaction, rebuilt from its events."""

    def __init__(self, start: dict[str, Any]) -> None:
        self._step = dict(start)
        self._arguments: list[str] = []

    def _pieces(self, name: str) -> list[Any]:
        pieces = self._step.get(name)
        # A list of the step's own: the start event keeps its.
        self._step[name] = list(pieces) if isinstance(pieces, list) else []
        return self._step[name]  # type: ignore[no-any-return]

    def add(self, delta: dict[str, Any]) -> None:
        kind = delta.get("type")
        if kind == _TEXT_DELTA:
            _add_text(self._pieces("content"), delta)
        elif kind == _ARGUMENTS_DELTA:
            fragment = delta.get("arguments")
            if isinstance(fragment, str):
                self._arguments.append(fragment)
        elif kind == _SUMMARY_DELTA:
            self._pieces("summary").append(delta.get("content"))
        elif kind == _SIGNATURE_DELTA:
            self._step["signature"] = delta.get("signature")
        elif kind is not None and kind == self._step.get("type"):
            _merge(self._step, delta)
        else:
            self._pieces("content").append(delta)

    def whole(self) -> dict[str, Any]:
        """The step so far. Argument fragments that do not make a JSON value
        (a call the stream ended inside) are kept as the text received."""
        if not self._arguments:
            return self._step
        text = "".join(self._arguments)
        try:
            arguments = json.loads(text)
        except ValueError:
            arguments = text
        return {**self._step, "arguments": arguments}


def _assemble(events: list[Any]) -> dict[str, Any] | None:
    """The interaction a stream's events describe, as a dict: the last
    lifecycle event's, with the steps rebuilt from the step events when it
    carries none (see :class:`_StreamAccumulator`)."""
    interaction: dict[str, Any] = {}
    steps: dict[Any, _Step] = {}
    for event in events:
        kind = _event_type(event)
        if kind in _LIFECYCLE:
            interaction.update(_received(_field(event, "interaction")))
        elif kind == _STATUS_UPDATE:
            interaction["status"] = _status(event) or interaction.get("status")
        elif kind == _STEP_START:
            steps[_field(event, "index")] = _Step(_received(_field(event, "step")))
        elif kind == _STEP_DELTA:
            step = steps.setdefault(_field(event, "index"), _Step({}))
            step.add(_received(_field(event, "delta")))
    if steps and not interaction.get("steps"):
        interaction["steps"] = [step.whole() for step in steps.values()]
    return interaction or None


class _StreamAccumulator:
    """Assembles a streamed interaction into the one a call that is not
    streamed returns, which the SDK does not do itself: the interaction of
    the ``interaction.completed`` event, which has no steps, with its steps
    rebuilt. The text of a step is joined, its argument fragments joined and
    parsed, a thought's summary and signature kept, any other piece kept
    whole. Events are kept as they arrive and read once, when the stream
    settles. Without ``steps`` only the events about the interaction are
    kept: its status and errors tell how the call ended."""

    def __init__(self, *, steps: bool) -> None:
        self._events: list[Any] = []
        self._kinds = _LIFECYCLE | {_STATUS_UPDATE}
        if steps:
            self._kinds |= {_STEP_START, _STEP_DELTA}

    def add(self, chunk: Any) -> None:
        if _event_type(chunk) in self._kinds:
            self._events.append(chunk)

    def message(self) -> Any | None:
        return _assemble(self._events)


class InteractionsProvider(GoogleProvider):
    """Provider adapter for the Interactions API: a
    :class:`~flightdeck_sensor.providers.google.GoogleProvider` (vendor,
    platform, scope) that reads interactions.

    All methods are safe to call on the hot path. None of them raise
    exceptions -- failures return zero/empty defaults.
    """

    def __init__(
        self,
        capture_prompts: bool = False,
        platform: str | None = None,
        *,
        local: bool = False,
        inference_scope: str | None = None,
        sent: SentInteraction | None = None,
    ) -> None:
        super().__init__(capture_prompts, platform, local=local, inference_scope=inference_scope)
        self._interaction = sent if sent is not None else SentInteraction()

    # -- request -------------------------------------------------------

    def get_model(self, request_kwargs: dict[str, Any]) -> str:
        """The ``model`` argument as given, else the ``agent`` id: an agent
        run names no model, and the price catalogue lists the agents Google
        prices by their ids."""
        try:
            return (
                _text(_argument(request_kwargs, "model"))
                or _text(_argument(request_kwargs, "agent"))
                or ""
            )
        except Exception:
            return ""

    def model_swappable(self, request_kwargs: dict[str, Any]) -> bool:
        """False for a request that names an agent: it has no model to
        swap, and the SDK refuses one that names both."""
        try:
            return _argument(request_kwargs, "agent") is None
        except Exception:
            return True

    def estimate_tokens(self, request_kwargs: dict[str, Any]) -> tuple[int, str]:
        """Estimate input tokens from the characters of the request's
        ``input``, ``system_instruction`` and ``tools``, four to a token,
        with each inline payload at the allowance a ``generate_content``
        call gives it."""
        try:
            chars, payloads = _measure(
                [
                    _argument(request_kwargs, name)
                    for name in ("input", "system_instruction", "tools")
                ]
            )
            return (
                chars // _CHARS_PER_TOKEN_ESTIMATE + payloads * _INLINE_DATA_TOKEN_ALLOWANCE,
                "heuristic",
            )
        except Exception as exc:
            # Class name only: the exception text can echo the request.
            _log.debug("interaction estimate failed (%s)", type(exc).__name__)
            return 0, "none"

    # -- response ------------------------------------------------------

    def extract_usage(self, response: Any) -> TokenUsage:
        """Tokens of an ``Interaction`` (see the module docstring)."""
        try:
            return _usage(_field(response, "usage")) or TokenUsage()
        except Exception:
            return TokenUsage()

    def usage_from_stream_chunk(self, chunk: Any) -> TokenUsage | None:
        """The whole call's usage on ``interaction.completed``, and the
        running count some streams report before it, on ``step.stop`` or
        ``interaction.status_update``, or in the metadata of a
        ``step.delta``."""
        try:
            kind = _event_type(chunk)
            if kind == _COMPLETED:
                return _usage(_field(_field(chunk, "interaction"), "usage"))
            if kind in (_STEP_STOP, _STATUS_UPDATE):
                return _usage(_field(chunk, "usage"), running=True)
            if kind == _STEP_DELTA:
                return _usage(_field(_field(chunk, "metadata"), "total_usage"), running=True)
            return None
        except Exception:
            return None

    def stream_accumulator(
        self, stream: Any, request_kwargs: dict[str, Any]
    ) -> StreamAccumulator | None:
        """Always one, because the interaction's errors are read from it.
        It rebuilds the steps when something reads them: content capture, or
        a request whose answer may hold tool calls (it offers tools, or runs
        an agent, which has its own)."""
        try:
            may_call = bool(_argument(request_kwargs, "tools")) or not self.model_swappable(
                request_kwargs
            )
        except Exception:
            may_call = False
        return _StreamAccumulator(steps=self._capture_prompts or may_call)

    def chunk_completes_stream(self, chunk: Any) -> bool:
        try:
            return _event_type(chunk) == _COMPLETED
        except Exception:
            return False

    def response_stop_reason(self, response: Any) -> str | None:
        """The interaction's ``status``, verbatim (``completed``,
        ``requires_action``, ``incomplete``, ``failed``, ...)."""
        try:
            return _status(response)
        except Exception:
            return None

    def stop_reason_from_stream_chunk(self, chunk: Any) -> str | None:
        """The status a stream's event ends the interaction with."""
        try:
            kind = _event_type(chunk)
            if kind == _COMPLETED:
                return _status(_field(chunk, "interaction"))
            status = _status(chunk) if kind == _STATUS_UPDATE else None
            return None if status in _RUNNING else status
        except Exception:
            return None

    def failure_of(self, response: Any) -> str | None:
        """The code of the first error of an interaction that failed after
        an HTTP 200 (a gRPC status name), or ``failed`` when it names
        none."""
        try:
            if _status(response) != _FAILED:
                return None
            for error in _field(response, "errors") or ():
                code = _text(_field(error, "code"))
                if code is not None:
                    return code
            return _FAILED
        except Exception:
            return None

    def failure_from_stream_chunk(self, chunk: Any) -> str | None:
        """The code of an ``error`` event, which the SDK hands on like any
        other event; ``error`` when it names none."""
        try:
            if _event_type(chunk) != _ERROR:
                return None
            return _text(_field(_field(chunk, "error"), "code")) or _ERROR
        except Exception:
            return None

    def _details(self, interaction: Any) -> CallDetails | None:
        """The served model and the service tier of an interaction, the
        tier from the response header when the interaction names none;
        ``None`` for an object that is not an interaction."""
        if _status(interaction) is None:
            return None
        return CallDetails(
            model_served=_text(_field(interaction, "model")),
            service_tier=_text(_field(interaction, "service_tier"))
            or _text(_header(self._interaction.headers, _SERVICE_TIER_HEADER)),
        )

    def call_details(self, response: Any) -> CallDetails | None:
        try:
            return self._details(response)
        except Exception:
            return None

    def call_details_from_stream_chunk(self, chunk: Any) -> CallDetails | None:
        try:
            if _event_type(chunk) not in _LIFECYCLE:
                return None
            return self._details(_field(chunk, "interaction"))
        except Exception:
            return None

    def extract_output_dimensions(self, response: Any) -> dict[str, int] | None:
        """An interaction returns no embeddings."""
        return None

    def extract_tool_invocations(self, response: Any) -> list[ToolInvocation]:
        """One :class:`ToolInvocation` per step that is a call: a function
        or an MCP server's tool under its own name, a tool Google hosts
        under the step's type. A result step is never one."""
        try:
            calls = (_call_of(step) for step in _field(response, "steps") or ())
            return [call for call in calls if call is not None]
        except Exception as exc:
            _log.debug("extract_tool_invocations failed (%s)", type(exc).__name__)
            return []

    # -- content -------------------------------------------------------

    def _stored_response(self, response: Any) -> dict[str, Any]:
        """The interaction as received: the response body of a call that is
        not streamed, else the assembled stream, else the SDK object's
        dump."""
        body = self._interaction.body
        if body:
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
        return {k: v for k, v in dict_copy(_received(response)).items() if k not in _SDK_FIELDS}

    def extract_content(
        self,
        request_kwargs: dict[str, Any],
        response: Any,
        event_type: Any = None,
    ) -> PromptContent | None:
        """The request and the response as sent and received: ``input``,
        ``system`` and ``tools`` the body's ``input``,
        ``system_instruction`` and ``tools``, ``response`` the interaction
        (see :meth:`_stored_response`); ``messages`` stays empty, as the API
        has no messages parameter. A call whose request was not recorded is
        stored without content, with a warning once. ``None`` when
        capture_prompts is off. Never raises."""
        if not self._capture_prompts:
            return None
        try:
            request = self._interaction.request
            sent = json.loads(request) if request else None
            if not isinstance(sent, dict):
                _warn_once("interaction request")
                return None
            return PromptContent(
                system=sent.get("system_instruction"),
                messages=[],
                tools=sent.get("tools"),
                response=self._stored_response(response),
                provider=GOOGLE,
                model=self.get_model(request_kwargs),
                session_id="",
                event_id="",
                captured_at=datetime.now(UTC).isoformat(),
                input=sent.get("input"),
            )
        except Exception as exc:
            _log.debug("extract_content failed (%s)", type(exc).__name__)
            return None
