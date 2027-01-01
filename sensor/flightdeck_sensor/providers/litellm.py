"""Litellm provider: token estimation and usage extraction.

litellm (https://github.com/BerriAI/litellm) routes calls to many
underlying providers via a single ``completion()`` / ``acompletion()``
entry point and returns a ``ModelResponse`` whose shape mirrors the
OpenAI chat-completion schema. This adapter extracts model, usage, and
tool invocations from that shape.

It is deliberately NOT a subclass of :class:`OpenAIProvider` even
though the wire formats are nearly identical -- the whole point of the
litellm interceptor is that litellm-routed calls have distinct
interception semantics
(different entry point, different underlying transports), so keeping
the adapter separate makes the boundary explicit for future readers.

All methods are safe to call on the hot path. None raise -- failures
return zero/empty defaults. See :class:`AnthropicProvider` /
:class:`OpenAIProvider` for the protocol and error-handling pattern.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC
from typing import Any

from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.core.types import CallDetails, TokenUsage
from flightdeck_sensor.providers._access import field as _field
from flightdeck_sensor.providers._access import stored_vector, token_count, vector_dimension
from flightdeck_sensor.providers.openai import (
    _BINARY_INPUT_TOKEN_ALLOWANCE,
    _without_binary_payloads,
)
from flightdeck_sensor.providers.protocol import (
    PromptContent,
    StreamAccumulator,
    ToolInvocation,
    finish_reason_of,
)

_log = logging.getLogger("flightdeck_sensor.providers.litellm")

_CHARS_PER_TOKEN_ESTIMATE = 4


def _embedding_input(given: Any) -> tuple[list[str], int]:
    """An embeddings ``input`` (a string, a list of strings, a list of
    token ids or a list of token-id lists) for the estimator: the texts to
    count, and the tokens known without counting. Those are its token ids
    and, for each inline binary payload (an image as a base64 data URL),
    the fixed allowance the OpenAI adapter gives one. Any other item is
    counted as its text."""
    texts: list[str] = []
    known = 0
    for item in given if isinstance(given, (list, tuple)) else [given]:
        if isinstance(item, int):
            known += 1
        elif isinstance(item, (list, tuple)) and item and isinstance(item[0], int):
            known += len(item)
        elif item is not None:
            text, payloads = _without_binary_payloads(item)
            known += payloads * _BINARY_INPUT_TOKEN_ALLOWANCE
            texts.append(text if isinstance(text, str) else str(text))
    return texts, known


def _assembled_response(stream: Any) -> dict[str, Any] | None:
    """``litellm.stream_chunk_builder`` over the chunks the wrapper kept,
    dumped to a plain dict with ``usage`` included; ``None`` when there
    are no chunks or the builder raises."""
    chunks = getattr(stream, "chunks", None)
    if not isinstance(chunks, list) or not chunks:
        return None
    try:
        import litellm as _litellm

        built = _litellm.stream_chunk_builder(chunks)
        if built is None or not hasattr(built, "model_dump"):
            return None
        dumped: dict[str, Any] = built.model_dump()
        usage = getattr(built, "usage", None)
        if "usage" not in dumped and usage is not None and hasattr(usage, "model_dump"):
            dumped["usage"] = usage.model_dump()
        return dumped
    except Exception as exc:
        log_fault(
            _log,
            "assemble a litellm stream; storing the text of its chunks",
            exc,
            level=logging.DEBUG,
        )
        return None


def _stream_text(stream: Any) -> str | None:
    """The response text of a streamed call, assembled from the chunks
    litellm's wrapper keeps (``chunks``), or ``None`` when it kept none.
    Text deltas only; streamed tool calls are not assembled."""
    chunks = getattr(stream, "chunks", None)
    if not isinstance(chunks, list):
        return None
    pieces: list[str] = []
    for chunk in chunks:
        for choice in getattr(chunk, "choices", None) or []:
            delta = getattr(choice, "delta", None)
            content = getattr(delta, "content", None) if delta is not None else None
            if isinstance(content, str):
                pieces.append(content)
    return "".join(pieces) if pieces else None


def _stream_response_summary(stream: Any) -> dict[str, Any]:
    """What a streamed call stores as its captured ``response``: the
    response litellm's own ``stream_chunk_builder`` assembles from the
    chunks the wrapper kept (the assistant message, ``model`` and
    ``usage``, the shape a non-streamed litellm response has), or, when
    the builder cannot be used, the id, model, finish reason and the
    text assembled here.

    Never the wrapper's ``__dict__``: that carries the request's messages
    a second time, ``_hidden_params`` (the caller's ``api_base``
    verbatim, so a userinfo password or a query token), the provider's
    response headers (``Set-Cookie``, organisation and project headers),
    ``stream_options``, the logging object and the SDK stream. A denylist
    would leak whatever a litellm upgrade adds, so only the assembled
    response is read."""
    built = _assembled_response(stream)
    if built is not None:
        return built
    finish_reason = getattr(stream, "received_finish_reason", None)
    summary: dict[str, Any] = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": _stream_text(stream)},
                "finish_reason": finish_reason if isinstance(finish_reason, str) else None,
            }
        ]
    }
    response_id = getattr(stream, "response_id", None)
    if isinstance(response_id, str):
        summary["id"] = response_id
    model = getattr(stream, "model", None)
    if isinstance(model, str):
        summary["model"] = model
    return summary


def _count(value: Any) -> int | None:
    """A provider-supplied counter, or ``None`` when it is not a real
    integer (absent, ``None``, a bool, or some object standing in for the
    usage): the sensor never guesses a cache count."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _cache_breakdown(usage: Any) -> tuple[int, int]:
    """``(cache_read, cache_creation)`` from a litellm ``Usage``: the
    ``prompt_tokens_details`` wrapper first, then the Anthropic-named
    attributes litellm sets on older shapes. Zeros when absent."""
    details = _field(usage, "prompt_tokens_details")
    cache_read = _count(_field(details, "cached_tokens"))
    cache_creation = _count(_field(details, "cache_creation_tokens"))
    if cache_read is None:
        cache_read = _count(getattr(usage, "cache_read_input_tokens", None))
    if cache_creation is None:
        cache_creation = _count(getattr(usage, "cache_creation_input_tokens", None))
    return cache_read or 0, cache_creation or 0


class LitellmProvider:
    """Provider adapter for litellm's completion / acompletion surface.

    Response shape is OpenAI-compatible (``.usage.prompt_tokens`` /
    ``.usage.completion_tokens`` / ``.choices[0].message.tool_calls``),
    so extraction mirrors :class:`OpenAIProvider`. Token estimation
    delegates to ``litellm.token_counter()`` which is model-aware
    across every provider litellm supports, with a char heuristic
    fallback when the call fails.
    """

    name = "litellm"

    # Request parameters that name other models litellm may run in place
    # of ``model``: ``fallbacks`` (tried in turn when an attempt fails,
    # through litellm's fallback loop) and ``context_window_fallback_dict``
    # (a bigger model retried on a context-window error, inside litellm's
    # own call wrapper). Both are honoured by ``completion``, and so by
    # every entry point that reaches it with the caller's arguments:
    # ``text_completion``, and ``responses`` on a provider without a
    # native Responses API, which litellm bridges through ``completion``.
    # A DEGRADE policy drops them, so the degrade target is the only model
    # litellm itself can run (see ``base._pre_call``); a provider that
    # routes on its own servers (OpenRouter's ``models`` / ``route`` in
    # ``extra_body``, SAP's ``fallback_sap_modules``) keeps those
    # parameters and may still serve another model. Every adapter keeps
    # this tuple, since an entry point that ignores the parameters (a
    # native Responses route, ``embedding``) loses nothing by the drop.
    model_alternative_params: tuple[str, ...] = ("fallbacks", "context_window_fallback_dict")

    def __init__(self, capture_prompts: bool = False) -> None:
        self._capture_prompts = capture_prompts
        # The streamed call's outer-call mark (``base.OuterCall``), set by
        # the litellm interceptor: the OpenAI interceptor leaves the
        # provider's usage on it when litellm sends the request through
        # the OpenAI SDK.
        self.outer_call: Any = None

    @property
    def vendor(self) -> str | None:
        # litellm routes one call surface to every vendor; the worker
        # derives the vendor from the model id.
        return None

    @property
    def local(self) -> bool:
        # The base URL a call goes to is chosen per call inside litellm
        # and is not visible here; a self-hosted model reports a zero
        # response_cost, which prices it at nothing either way.
        return False

    @property
    def inference_scope(self) -> str | None:
        return None

    def estimate_tokens(self, request_kwargs: dict[str, Any]) -> tuple[int, str]:
        """Estimate input tokens; returns ``(count, source)``.

        litellm.token_counter is model-aware across every provider it
        supports. Source is ``"tiktoken"`` for that path, ``"heuristic"``
        for the char/4 fallback, or ``"none"`` when extraction fails.
        An embeddings call has an ``input`` and no ``messages``.
        """
        if "input" in request_kwargs and "messages" not in request_kwargs:
            return self._estimate_embedding(request_kwargs)
        try:
            import litellm as _litellm

            messages = request_kwargs.get("messages", [])
            model = request_kwargs.get("model", "")
            count = _litellm.token_counter(model=model, messages=messages)
            return token_count(count), "tiktoken"
        except Exception as exc:
            log_fault(
                _log,
                "count a call's tokens with litellm; estimating them from its characters",
                exc,
                level=logging.DEBUG,
            )

        try:
            messages = request_kwargs.get("messages", [])
            tools = request_kwargs.get("tools", [])
            text = str(messages) + str(tools)
            return len(text) // _CHARS_PER_TOKEN_ESTIMATE, "heuristic"
        except Exception:
            return 0, "none"

    def _estimate_embedding(self, request_kwargs: dict[str, Any]) -> tuple[int, str]:
        """:meth:`estimate_tokens` for an embeddings call: the tokens of its
        ``input`` (:func:`_embedding_input`)."""
        try:
            texts, known = _embedding_input(request_kwargs["input"])
        except Exception:
            return 0, "none"
        try:
            import litellm as _litellm

            count = _litellm.token_counter(model=request_kwargs.get("model", ""), text=texts)
            return known + token_count(count), "tiktoken"
        except Exception as exc:
            log_fault(
                _log,
                "count an embeddings call's tokens with litellm; estimating them from its "
                "characters",
                exc,
                level=logging.DEBUG,
            )
        return known + sum(map(len, texts)) // _CHARS_PER_TOKEN_ESTIMATE, "heuristic"

    def extract_response_metadata(self, response: Any) -> dict[str, Any] | None:
        """litellm normalises away most provider-specific headers; expose
        what is reachable on the ModelResponse object."""
        try:
            request_id = getattr(response, "id", None) or getattr(
                response,
                "_request_id",
                None,
            )
            model = getattr(response, "model", None)
            out: dict[str, Any] = {}
            if request_id:
                out["request_id"] = str(request_id)
            if model:
                out["model_info"] = str(model)
            return out or None
        except Exception:
            return None

    def extract_output_dimensions(self, response: Any) -> dict[str, int] | None:
        """For litellm.embedding() responses: return ``{count, dimension}``.

        Shape mirrors OpenAI: ``response.data[i].embedding``.
        """
        try:
            data = getattr(response, "data", None) or (
                response.get("data") if isinstance(response, dict) else None
            )
            if not data:
                return None
            count = len(data)
            first = data[0]
            dimension = vector_dimension(_field(first, "embedding"))
            if dimension is None:
                return None
            return {"count": count, "dimension": dimension}
        except Exception:
            return None

    def extract_usage(self, response: Any) -> TokenUsage:
        """Extract token counts from a litellm ``ModelResponse``.

        ``response.usage.prompt_tokens`` / ``completion_tokens`` match
        the OpenAI chat-completion shape regardless of the underlying
        provider litellm routed the call to, and ``prompt_tokens``
        already includes any cached or cache-written tokens (litellm sums
        Anthropic's three input counters into it). The cache breakdown
        litellm exposes under ``usage.prompt_tokens_details``
        (``cached_tokens``, ``cache_creation_tokens``), or as the
        Anthropic-named ``cache_read_input_tokens`` /
        ``cache_creation_input_tokens`` attributes on older shapes, is
        surfaced on the separate cache fields without being added to
        the input sum again. Returns ``TokenUsage(0, 0)`` on any failure
        -- never raises.
        """
        try:
            usage = getattr(response, "usage", None)
            if usage is None:
                return TokenUsage(input_tokens=0, output_tokens=0)
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
            cache_read, cache_creation = _cache_breakdown(usage)
            return TokenUsage(
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                cache_read_tokens=cache_read,
                cache_creation_tokens=cache_creation,
                reasoning_tokens=_count(
                    _field(_field(usage, "completion_tokens_details"), "reasoning_tokens")
                ),
            )
        except Exception:
            return TokenUsage(input_tokens=0, output_tokens=0)

    def shown_usage_is_the_providers(self) -> bool:
        """Whether usage litellm shows on its stream's chunks can be the
        provider's. Not when the request went through the OpenAI SDK: the
        OpenAI interceptor handed the provider's counts over on the call's
        mark, and what litellm shows may be its own count of a stream whose
        usage chunk it never saw. Not when the provider was not asked for
        usage and sends none either: what litellm shows is then its own
        count."""
        mark = self.outer_call
        return not (
            getattr(mark, "sent_through_sdk", False) or getattr(mark, "usage_unasked", False)
        )

    def usage_from_stream_chunk(self, chunk: Any) -> TokenUsage | None:
        """Usage on litellm's trailing streaming chunk, when litellm shows
        the provider's there (:meth:`shown_usage_is_the_providers`); same
        fields as a response."""
        try:
            if getattr(chunk, "usage", None) is None or not self.shown_usage_is_the_providers():
                return None
            result = self.extract_usage(chunk)
            return result if result.total > 0 else None
        except Exception:
            return None

    def call_details(self, response: Any) -> CallDetails | None:
        """The served model and the cost litellm computed for the call
        (``_hidden_params["response_cost"]``, reported as
        ``cost_source="agent"``: litellm prices it from its own catalogue,
        including any custom pricing the caller registered)."""
        try:
            return _litellm_details(response)
        except Exception:
            return None

    def call_details_from_stream_chunk(self, chunk: Any) -> CallDetails | None:
        """A streamed chunk names the model; the final one may carry
        litellm's computed cost as a response does."""
        try:
            return _litellm_details(chunk)
        except Exception:
            return None

    def cost_of_stream(self, stream: Any, details: CallDetails) -> float | None:
        """The cost a streamed call reports: zero for an answer from
        litellm's cache; else the cost its last chunk carried (``details``);
        else zero for a free call (:func:`_call_is_free`). ``None``
        otherwise: a cost the stream does not carry is the server's to
        estimate. The figure on the stream object is not one: litellm sets it
        when the stream opens, before any token of the answer."""
        try:
            chat = _chat_stream(stream)
            if _field(getattr(chat, "_hidden_params", None), "cache_hit") is True:
                return 0.0
            if details.cost_reported is not None:
                return details.cost_reported
            return 0.0 if _call_is_free(chat) else None
        except Exception as exc:
            log_fault(_log, "read the cost of a litellm stream", exc, level=logging.DEBUG)
            return None

    def usage_from_finished_stream(self, stream: Any) -> TokenUsage | None:
        """The provider's usage for a stream that did not show it. For a
        request litellm sent through the OpenAI SDK, the counts the OpenAI
        interceptor read from it (left on the call's mark) and nothing
        else; for a provider not asked for usage, nothing; otherwise those
        litellm keeps on its stream (:func:`kept_usage`), else nothing.
        Nothing means the pre-call estimate."""
        mark = self.outer_call
        if getattr(mark, "sent_through_sdk", False):
            handed = getattr(mark, "usage", None)
            return handed if isinstance(handed, TokenUsage) and handed.total > 0 else None
        if getattr(mark, "usage_unasked", False):
            return None
        return self.kept_usage(stream)

    def _with_handed_usage(self, response: dict[str, Any]) -> dict[str, Any]:
        """The stored response of a stream litellm sent through the OpenAI
        SDK: litellm's assembled response, its ``usage`` the provider's
        usage object (as the OpenAI interceptor kept it from the usage
        chunk, with the fields the provider returned) where litellm's own
        does not carry the provider's counts. That is where litellm never
        saw the chunk (the interceptor asked for it and took it out) or did
        not keep it (1.83 discards a usage chunk it does not show), and
        assembled zeros or its own count of the prompt instead."""
        mark = self.outer_call
        returned = getattr(mark, "returned_usage", None)
        if not getattr(mark, "sent_through_sdk", False) or not isinstance(returned, dict):
            return response
        if _same_counts(response.get("usage"), returned):
            return response
        return {**response, "usage": returned}

    def kept_usage(self, stream: Any) -> TokenUsage | None:
        """The usage litellm keeps on its stream without showing it, read
        from the chunks its ``CustomStreamWrapper`` keeps (``chunks``; a
        ``text_completion`` stream's inner wrapper), every attribute
        checked: a missing attribute, another shape, or counts that are
        not non-negative integers give ``None`` (the estimate), never an
        exception and never a guessed number. The counts are cumulative,
        so the largest of each wins."""
        try:
            target = stream
            if type(target).__name__ == "TextCompletionStreamWrapper":
                target = getattr(target, "completion_stream", None)
            if type(target).__name__ != "CustomStreamWrapper":
                return None
            chunks = getattr(target, "chunks", None)
            if not isinstance(chunks, list):
                return None
            best: TokenUsage | None = None
            for chunk in chunks:
                usage = getattr(chunk, "usage", None)
                if usage is None:
                    continue
                prompt = _count(_field(usage, "prompt_tokens"))
                completion = _count(_field(usage, "completion_tokens"))
                if prompt is None or completion is None:
                    continue
                found = self.extract_usage(chunk)
                if found.input_tokens != prompt or found.output_tokens != completion:
                    continue
                best = found if best is None else _larger(best, found)
            return best if best is not None and best.total > 0 else None
        except Exception:
            return None

    def stream_completed(self, stream: Any) -> bool | None:
        """litellm stream wrappers do not track completion."""
        return None

    def final_message(self, stream: Any) -> Any | None:
        """litellm stream wrappers assemble no final message."""
        return None

    def stream_accumulator(
        self, stream: Any, request_kwargs: dict[str, Any]
    ) -> StreamAccumulator | None:
        """None: the litellm interceptor assembles a streamed response
        with litellm's own ``stream_chunk_builder``."""
        return None

    def text_from_stream_chunk(self, chunk: Any) -> str | None:
        """litellm stream wrappers have no ``text_stream``."""
        return None

    def chunk_completes_stream(self, chunk: Any) -> bool:
        """A chunk carrying ``usage``, the last one (litellm mirrors the
        OpenAI chat chunk shape, where the usage chunk follows the
        ``finish_reason`` chunk)."""
        try:
            return getattr(chunk, "usage", None) is not None
        except Exception:
            return False

    def extract_content(
        self,
        request_kwargs: dict[str, Any],
        response: Any,
        event_type: Any = None,
    ) -> PromptContent | None:
        """Extract full prompt payload for storage.

        Returns ``None`` when ``capture_prompts`` is False. litellm has
        no separate system field -- system role (when present) is in
        the messages list, same as OpenAI. Never raises.

        When ``event_type == EventType.EMBEDDINGS`` the request is
        ``litellm.embedding(model=..., input=...)``, its ``input`` a
        string, a list of strings, a list of token ids or a list of
        token-id lists; capture the ``input`` parameter as passed into
        ``PromptContent.input`` and into
        ``PromptContent.embedding_output`` the ``embedding`` of each of
        the response's ``data`` entries that has one (an empty list
        when none has; None when the response carries no ``data`` or
        reading it fails), and leave the chat-shaped slots empty
        (``response`` is ``{}``). Mirrors the OpenAI provider's
        embeddings branch -- the dashboard renders both via
        ``EmbeddingsContentViewer``.
        """
        if not self._capture_prompts:
            return None
        try:
            from datetime import datetime

            from flightdeck_sensor.core.types import EventType

            now_iso = datetime.now(UTC).isoformat()
            model = request_kwargs.get("model", "")

            if event_type == EventType.EMBEDDINGS:
                vectors: list[Any] | None = None
                try:
                    data = getattr(response, "data", None) or (
                        response.get("data") if isinstance(response, dict) else None
                    )
                    if data:
                        vectors = []
                        for entry in data:
                            # ``_field``, not ``or``: an empty string is a
                            # vector as returned too.
                            emb = _field(entry, "embedding")
                            if emb is not None:
                                vectors.append(stored_vector(emb))
                except Exception:
                    vectors = None
                return PromptContent(
                    system=None,
                    messages=[],
                    tools=None,
                    response={},
                    provider="litellm",
                    model=model,
                    session_id="",
                    event_id="",
                    captured_at=now_iso,
                    input=request_kwargs.get("input"),
                    embedding_output=vectors,
                )

            resp_dict: dict[str, Any] = {}
            if hasattr(response, "model_dump"):
                resp_dict = response.model_dump()
            elif hasattr(response, "__dict__"):
                # A streamed call settles with litellm's
                # ``CustomStreamWrapper`` as the response. Only the
                # allowlisted response fields are stored (see
                # _stream_response_summary); the wrapper's own state is
                # never dumped.
                resp_dict = self._with_handed_usage(_stream_response_summary(response))
            else:
                # No response stores an empty one; anything else (a dict) is
                # stored as it is, which the transport sends when JSON can
                # write it, never as its string form.
                resp_dict = {} if response is None else response

            return PromptContent(
                system=None,
                messages=request_kwargs.get("messages", []),
                tools=request_kwargs.get("tools"),
                response=resp_dict,
                provider="litellm",
                model=model,
                session_id="",
                event_id="",
                captured_at=now_iso,
            )
        except Exception as exc:
            log_fault(_log, "read a call's content; it is reported without it", exc)
            return None

    def get_model(self, request_kwargs: dict[str, Any]) -> str:
        """Extract the model name from request kwargs."""
        try:
            model: str = request_kwargs["model"]
            return model
        except (KeyError, TypeError):
            return ""

    def response_stop_reason(self, response: Any) -> str | None:
        """``choices[0].finish_reason`` of a ``ModelResponse``: litellm
        folds every provider's stop reason into OpenAI's vocabulary and
        raises nothing, so an Anthropic refusal routed through litellm
        arrives here as ``content_filter``. ``None`` when the response has
        no choices (embeddings)."""
        return finish_reason_of(response)

    def stop_reason_from_stream_chunk(self, chunk: Any) -> str | None:
        """``choices[0].finish_reason`` of a ``ModelResponseStream`` chunk
        that carries one; ``None`` for the content chunks before it."""
        return finish_reason_of(chunk)

    def extract_tool_invocations(self, response: Any) -> list[ToolInvocation]:
        """Parse tool_calls from a litellm ``ModelResponse``.

        litellm normalises every underlying provider's tool-call shape
        into OpenAI's ``choices[0].message.tool_calls`` format, each
        entry with ``function.name`` + ``function.arguments`` (JSON
        string). Returns an empty list on any failure. Never raises.
        """
        try:
            import json as _json

            choices = getattr(response, "choices", None)
            if not choices:
                return []
            first = choices[0]
            message = getattr(first, "message", None) or (
                first.get("message") if isinstance(first, dict) else None
            )
            if message is None:
                return []
            tool_calls = getattr(message, "tool_calls", None) or (
                message.get("tool_calls") if isinstance(message, dict) else None
            )
            if not tool_calls:
                return []

            invocations: list[ToolInvocation] = []
            for tc in tool_calls:
                fn = getattr(tc, "function", None) or (
                    tc.get("function") if isinstance(tc, dict) else None
                )
                if fn is None:
                    continue
                name = getattr(fn, "name", None) or (
                    fn.get("name") if isinstance(fn, dict) else None
                )
                args_raw = getattr(fn, "arguments", None) or (
                    fn.get("arguments") if isinstance(fn, dict) else None
                )
                tool_id = getattr(tc, "id", None) or (
                    tc.get("id") if isinstance(tc, dict) else None
                )
                if not name:
                    continue
                parsed_input: dict[str, Any] = {}
                if isinstance(args_raw, dict):
                    parsed_input = args_raw
                elif isinstance(args_raw, str) and args_raw:
                    with contextlib.suppress(Exception):
                        decoded = _json.loads(args_raw)
                        if isinstance(decoded, dict):
                            parsed_input = decoded
                invocations.append(
                    ToolInvocation(
                        name=str(name),
                        tool_input=parsed_input,
                        tool_id=str(tool_id) if tool_id else None,
                    )
                )
            return invocations
        except Exception as exc:
            log_fault(_log, "read a response's tool calls; none is reported", exc)
            return []


# The largest cost the ingestion API accepts (its events column holds
# six integer digits). A larger value is not a real per-call cost, and
# sending it would get the whole event rejected.
_MAX_REPORTED_COST = 999_999.99999999


# litellm bills these at zero without a catalogue entry: local servers, and Hugging Face's models.
_FREE_WITHOUT_AN_ENTRY = frozenset({"huggingface", "lemonade", "ollama", "ollama_chat"})


def _reportable(cost: Any) -> float | None:
    """``cost`` when it is a number the ingestion API accepts as one."""
    if isinstance(cost, bool) or not isinstance(cost, int | float):
        return None
    return float(cost) if 0 <= cost <= _MAX_REPORTED_COST else None


def _is_stream(obj: Any) -> bool:
    """Whether ``obj`` is one of litellm's stream objects, sync or async,
    and not a response or a chunk (which iterate over their fields)."""
    return hasattr(type(obj), "__next__") or hasattr(type(obj), "__anext__")


def _chat_stream(stream: Any) -> Any:
    """The stream object that holds litellm's record of the call: the chat
    stream that a ``text_completion`` stream, or a Responses stream litellm
    bridges, reads from; any other stream itself."""
    for name in ("completion_stream", "litellm_custom_stream_wrapper"):
        inner = getattr(stream, name, None)
        if isinstance(getattr(inner, "_hidden_params", None), dict):
            return inner
    return stream


def _says_free(entry: Any) -> bool | None:
    """Whether a price entry prices a call at nothing: input and output
    tokens at zero, and no other price above it. ``None`` for an entry that
    leaves it open."""
    if not isinstance(entry, dict):
        return None
    # A copy: these are litellm's own dicts, which its other threads write into.
    if any(v for k, v in dict_copy(entry).items() if "cost" in k and isinstance(v, int | float)):
        return False
    rates = (entry.get("input_cost_per_token"), entry.get("output_cost_per_token"))
    return None if None in rates else True


def _catalogue_entry(name: str) -> dict[str, Any] | None:
    """litellm's price entry for a model, or ``None``; also for one a Router
    wrote for a deployment (with its id and no mode), which litellm 1.83
    fills with zero rates nobody gave."""
    import litellm as _litellm

    entry = _litellm.model_cost.get(name)
    if not isinstance(entry, dict) or ("id" in entry and not entry.get("mode")):
        return None
    return entry


def _call_is_free(stream: Any) -> bool:
    """Whether the call behind a litellm stream costs nothing, by the first
    of these that says: the price the caller or the Router deployment gave,
    the model's entry in litellm's catalogue, and
    :data:`_FREE_WITHOUT_AN_ENTRY`. Read from memory only: litellm's own
    calculator and ``get_model_info`` can ask a server about the model."""
    call = getattr(stream, "logging_obj", None)
    given = getattr(call, "litellm_params", None)
    model = getattr(call, "model", None) or getattr(stream, "model", None)
    # A stream object can name the handler's provider ("openai" for zai).
    providers = (
        _field(getattr(call, "model_call_details", None), "custom_llm_provider"),
        getattr(stream, "custom_llm_provider", None),
    )
    entries = [
        given,
        _field(_field(given, "metadata"), "model_info"),
        _field(_field(given, "litellm_metadata"), "model_info"),
        *(_catalogue_entry(f"{provider}/{model}") for provider in providers),
    ]
    # Some models are listed without their provider's prefix.
    listed = _catalogue_entry(str(model))
    if listed is not None and listed.get("litellm_provider") in providers:
        entries.append(listed)
    for free in map(_says_free, entries):
        if free is not None:
            return free
    return not _FREE_WITHOUT_AN_ENTRY.isdisjoint(providers)


def _litellm_details(obj: Any) -> CallDetails | None:
    """The served model and litellm's computed cost on a response or
    chunk, or ``None`` when it carries neither. Only ``response_cost`` is
    read from ``_hidden_params``, which also holds the caller's
    ``api_base`` verbatim. The figure on a stream object is left out (see
    :meth:`LitellmProvider.cost_of_stream`)."""
    model = getattr(obj, "model", None)
    hidden = getattr(obj, "_hidden_params", None)
    reported = (
        _reportable(hidden.get("response_cost"))
        if isinstance(hidden, dict) and not _is_stream(obj)
        else None
    )
    details = CallDetails(
        model_served=model if isinstance(model, str) and model else None,
        cost_reported=reported,
        cost_source="agent" if reported is not None else None,
    )
    return None if details == CallDetails() else details


# ----------------------------------------------------------------------
# litellm.text_completion / litellm.responses
# ----------------------------------------------------------------------


def _dump(response: Any) -> dict[str, Any]:
    """A response object as the dict content capture stores; empty for
    anything that is not a response (a stream wrapper's own state, which
    holds the request and litellm's internals, is never dumped).
    pydantic's serializer warnings are silenced: litellm's bridged
    Responses object holds its ``usage`` as a plain dict, which pydantic
    reports on the caller's console, and the caller never asked for the
    dump."""
    if isinstance(response, dict):
        return response
    dump = getattr(response, "model_dump", None)
    if callable(dump):
        try:
            dumped = dump(warnings=False)
        except TypeError:  # a model_dump that takes no ``warnings``
            dumped = dump()
        if isinstance(dumped, dict):
            return dumped
    return {}


def _prompt_text(prompt: Any) -> str:
    """The text of a ``text_completion`` prompt for the estimator: a
    string, a list of strings joined, or token ids (one character per id,
    so the char heuristic does not price them at zero)."""
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        return "\n".join(
            p if isinstance(p, str) else " " * len(p) if isinstance(p, list) else " "
            for p in prompt
        )
    return "" if prompt is None else str(prompt)


_COUNT_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _same_counts(assembled: Any, returned: dict[str, Any]) -> bool:
    """Whether litellm's assembled ``usage`` carries the counts the
    provider returned."""
    return isinstance(assembled, dict) and all(
        assembled.get(name) == returned.get(name) for name in _COUNT_FIELDS
    )


def _larger(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    """Field by field, the larger of two cumulative usage snapshots."""
    return TokenUsage(
        input_tokens=max(a.input_tokens, b.input_tokens),
        output_tokens=max(a.output_tokens, b.output_tokens),
        cache_read_tokens=max(a.cache_read_tokens, b.cache_read_tokens),
        cache_creation_tokens=max(a.cache_creation_tokens, b.cache_creation_tokens),
        reasoning_tokens=b.reasoning_tokens if a.reasoning_tokens is None else a.reasoning_tokens,
    )


def _usage_total(usage: Any) -> int:
    """``prompt_tokens + completion_tokens`` of a litellm ``Usage``, zero
    for anything that is not one."""
    prompt = _count(_field(usage, "prompt_tokens")) or 0
    completion = _count(_field(usage, "completion_tokens")) or 0
    return prompt + completion


class _TextCompletionAccumulator:
    """Assembles a streamed ``text_completion`` (``TextCompletionResponse``
    chunks carrying ``choices[0].text``) into the response a non-streamed
    call returns, for content capture."""

    def __init__(self) -> None:
        self._pieces: list[str] = []
        self._id: Any = None
        self._model: Any = None
        self._finish_reason: str | None = None

    def add(self, chunk: Any) -> None:
        self._id = self._id or _field(chunk, "id")
        self._model = self._model or _field(chunk, "model")
        for choice in _field(chunk, "choices") or []:
            text = _field(choice, "text")
            if isinstance(text, str):
                self._pieces.append(text)
            reason = _field(choice, "finish_reason")
            if isinstance(reason, str):
                self._finish_reason = reason

    def message(self) -> Any | None:
        if not self._pieces and self._finish_reason is None:
            return None
        return {
            "id": self._id if isinstance(self._id, str) else None,
            "object": "text_completion",
            "model": self._model if isinstance(self._model, str) else None,
            "choices": [
                {"index": 0, "text": "".join(self._pieces), "finish_reason": self._finish_reason}
            ],
        }


class LitellmTextCompletionProvider(LitellmProvider):
    """Adapter for ``litellm.text_completion`` / ``atext_completion``.

    The request carries ``prompt`` (a string, a list of strings, or token
    ids) instead of ``messages``; the response is a
    ``TextCompletionResponse`` whose usage is litellm's chat ``Usage`` and
    whose ``choices[0]`` carries ``text`` and ``finish_reason``. A
    streamed call yields ``TextCompletionResponse`` chunks, every one of
    them with a ``Usage`` (zeros unless the chunk is litellm's trailing
    usage chunk), so the end of the stream is the chunk whose usage is
    not zero.
    """

    def estimate_tokens(self, request_kwargs: dict[str, Any]) -> tuple[int, str]:
        """Count the prompt as one user message (litellm sends it as one)."""
        try:
            text = _prompt_text(request_kwargs.get("prompt"))
            return super().estimate_tokens(
                {
                    "model": request_kwargs.get("model", ""),
                    "messages": [{"role": "user", "content": text}],
                }
            )
        except Exception:
            return 0, "none"

    def usage_from_stream_chunk(self, chunk: Any) -> TokenUsage | None:
        """The trailing chunk's usage; the zero ``Usage`` every other
        chunk carries is no usage."""
        try:
            if _usage_total(getattr(chunk, "usage", None)) == 0:
                return None
            return super().usage_from_stream_chunk(chunk)
        except Exception:
            return None

    def chunk_completes_stream(self, chunk: Any) -> bool:
        """The chunk carrying a usage that is not zero, the last one."""
        try:
            return _usage_total(getattr(chunk, "usage", None)) > 0
        except Exception:
            return False

    def stream_accumulator(
        self, stream: Any, request_kwargs: dict[str, Any]
    ) -> StreamAccumulator | None:
        """Only content capture reads the assembled text."""
        return _TextCompletionAccumulator() if self._capture_prompts else None

    def extract_content(
        self,
        request_kwargs: dict[str, Any],
        response: Any,
        event_type: Any = None,
    ) -> PromptContent | None:
        """The ``prompt`` verbatim in ``input`` (the request has no
        ``messages``) and the response. ``None`` when capture is off."""
        if not self._capture_prompts:
            return None
        try:
            from datetime import datetime

            return PromptContent(
                system=None,
                messages=[],
                tools=None,
                response=_dump(response),
                provider="litellm",
                model=request_kwargs.get("model", ""),
                session_id="",
                event_id="",
                captured_at=datetime.now(UTC).isoformat(),
                input=request_kwargs.get("prompt"),
            )
        except Exception as exc:
            log_fault(_log, "read a call's content; it is reported without it", exc)
            return None


# Responses API events after which no further output arrives, and the one
# that names why a response stopped early.
_RESPONSES_TERMINAL_EVENTS = frozenset(
    {"response.completed", "response.incomplete", "response.failed"}
)
_RESPONSES_INCOMPLETE_EVENT = "response.incomplete"
# Events that carry the response as it stands while it is still being
# generated (``status: "in_progress"``, no output yet).
_RESPONSES_SNAPSHOT_EVENTS = frozenset({"response.created", "response.in_progress"})
_RESPONSES_STATUS_INCOMPLETE = "incomplete"
# The Responses output item a function call the model issued arrives as.
_RESPONSES_FUNCTION_CALL = "function_call"


def _responses_messages(request_kwargs: dict[str, Any]) -> list[Any]:
    """Chat-shaped messages from a Responses request's ``instructions``
    and ``input`` (a string or a list of input items), for the estimator
    only."""
    out: list[Any] = []
    instructions = request_kwargs.get("instructions")
    if isinstance(instructions, str) and instructions:
        out.append({"role": "system", "content": instructions})
    inp = request_kwargs.get("input")
    if isinstance(inp, str):
        out.append({"role": "user", "content": inp})
    elif isinstance(inp, list | tuple):
        for item in inp:
            content = _field(item, "content")
            out.append(
                {"role": "user", "content": content if isinstance(content, str) else str(item)}
            )
    return out


class _ResponsesAccumulator:
    """Keeps the whole response a streamed Responses call's terminal event
    carries (``response.completed`` / ``.incomplete`` / ``.failed``).

    Until that event arrives it keeps the latest in-progress snapshot
    (``response.created`` / ``response.in_progress``), so a stream the
    caller leaves early still hands over a Responses object
    (``object: "response"``, ``status: "in_progress"``) for content
    capture, as the OpenAI SDK's own snapshot does. No output is folded
    into it; the text deltas are not assembled."""

    def __init__(self) -> None:
        self._final: Any = None
        self._snapshot: Any = None

    def add(self, event: Any) -> None:
        if self._final is not None:
            return
        kind = _field(event, "type")
        if kind in _RESPONSES_TERMINAL_EVENTS:
            self._final = _field(event, "response")
        elif kind in _RESPONSES_SNAPSHOT_EVENTS:
            response = _field(event, "response")
            if response is not None:
                self._snapshot = response

    def message(self) -> Any | None:
        return self._final if self._final is not None else self._snapshot


class LitellmResponsesProvider(LitellmProvider):
    """Adapter for ``litellm.responses`` / ``aresponses``.

    litellm returns the Responses API shape on every route, a native one
    (OpenAI) and one it bridges through chat completions (Anthropic):
    ``usage.input_tokens`` / ``output_tokens`` with
    ``input_tokens_details.cached_tokens`` and
    ``output_tokens_details.reasoning_tokens``, tool calls as
    ``function_call`` items in ``output``, ``status`` /
    ``incomplete_details`` for a response cut short. A streamed call
    yields Responses events; the terminal one carries the whole response
    and its usage.
    """

    def estimate_tokens(self, request_kwargs: dict[str, Any]) -> tuple[int, str]:
        """Count ``instructions`` and ``input`` as chat messages."""
        try:
            return super().estimate_tokens(
                {
                    "model": request_kwargs.get("model", ""),
                    "messages": _responses_messages(request_kwargs),
                    "tools": request_kwargs.get("tools", []),
                }
            )
        except Exception:
            return 0, "none"

    def extract_usage(self, response: Any) -> TokenUsage:
        """``input_tokens`` / ``output_tokens`` (``input_tokens`` already
        includes the cached tokens, as ``prompt_tokens`` does); the chat
        shape when a route hands that back instead. Never raises."""
        try:
            usage = _field(response, "usage")
            input_tokens = _count(_field(usage, "input_tokens"))
            output_tokens = _count(_field(usage, "output_tokens"))
            if input_tokens is None and output_tokens is None:
                return super().extract_usage(response)
            return TokenUsage(
                input_tokens=input_tokens or 0,
                output_tokens=output_tokens or 0,
                cache_read_tokens=_count(
                    _field(_field(usage, "input_tokens_details"), "cached_tokens")
                )
                or 0,
                reasoning_tokens=_count(
                    _field(_field(usage, "output_tokens_details"), "reasoning_tokens")
                ),
            )
        except Exception:
            return TokenUsage(input_tokens=0, output_tokens=0)

    def usage_from_stream_chunk(self, chunk: Any) -> TokenUsage | None:
        """The usage of the response a terminal event carries, when it is
        the provider's (:meth:`LitellmProvider.shown_usage_is_the_providers`:
        a Responses stream litellm bridges through a chat request it sends
        through the OpenAI SDK reports the counts handed over instead)."""
        try:
            if not self.shown_usage_is_the_providers():
                return None
            response = _field(chunk, "response")
            if response is None or _field(response, "usage") is None:
                return None
            result = self.extract_usage(response)
            return result if result.total > 0 else None
        except Exception:
            return None

    def call_details_from_stream_chunk(self, chunk: Any) -> CallDetails | None:
        """Responses events carry the model on ``event.response``."""
        try:
            response = _field(chunk, "response")
            return _litellm_details(response) if response is not None else None
        except Exception:
            return None

    def chunk_completes_stream(self, chunk: Any) -> bool:
        """A terminal Responses event."""
        try:
            return _field(chunk, "type") in _RESPONSES_TERMINAL_EVENTS
        except Exception:
            return False

    def stream_accumulator(
        self, stream: Any, request_kwargs: dict[str, Any]
    ) -> StreamAccumulator | None:
        """The terminal event's response (or, before it, the latest
        in-progress snapshot), kept always: the tool calls are read from
        it, and holding it costs one reference."""
        return _ResponsesAccumulator()

    def response_stop_reason(self, response: Any) -> str | None:
        """``incomplete_details.reason`` of a response whose ``status`` is
        ``incomplete``; ``None`` for a completed one."""
        try:
            if _field(response, "status") != _RESPONSES_STATUS_INCOMPLETE:
                return None
            reason = _field(_field(response, "incomplete_details"), "reason")
            return reason if isinstance(reason, str) else None
        except Exception:
            return None

    def stop_reason_from_stream_chunk(self, chunk: Any) -> str | None:
        """The reason a ``response.incomplete`` event names."""
        try:
            if _field(chunk, "type") != _RESPONSES_INCOMPLETE_EVENT:
                return None
            return self.response_stop_reason(_field(chunk, "response"))
        except Exception:
            return None

    def extract_tool_invocations(self, response: Any) -> list[ToolInvocation]:
        """The ``function_call`` items in ``output``. Never raises."""
        try:
            import json as _json

            invocations: list[ToolInvocation] = []
            for item in _field(response, "output") or []:
                if _field(item, "type") != _RESPONSES_FUNCTION_CALL:
                    continue
                name = _field(item, "name")
                if not isinstance(name, str) or not name:
                    continue
                args_raw = _field(item, "arguments")
                parsed_input: dict[str, Any] = {}
                if isinstance(args_raw, dict):
                    parsed_input = args_raw
                elif isinstance(args_raw, str) and args_raw:
                    with contextlib.suppress(Exception):
                        decoded = _json.loads(args_raw)
                        if isinstance(decoded, dict):
                            parsed_input = decoded
                call_id = _field(item, "call_id") or _field(item, "id")
                invocations.append(
                    ToolInvocation(
                        name=name,
                        tool_input=parsed_input,
                        tool_id=str(call_id) if call_id else None,
                    )
                )
            return invocations
        except Exception as exc:
            log_fault(_log, "read a response's tool calls; none is reported", exc)
            return []

    def extract_content(
        self,
        request_kwargs: dict[str, Any],
        response: Any,
        event_type: Any = None,
    ) -> PromptContent | None:
        """``instructions`` in ``system`` and ``input`` verbatim in
        ``input`` (the Responses API has no ``messages``), as the OpenAI
        adapter stores a Responses call. ``None`` when capture is off."""
        if not self._capture_prompts:
            return None
        try:
            from datetime import datetime

            instructions = request_kwargs.get("instructions")
            tools = request_kwargs.get("tools")
            return PromptContent(
                system=instructions if isinstance(instructions, str) else None,
                messages=[],
                tools=tools if isinstance(tools, list) else None,
                response=_dump(response),
                provider="litellm",
                model=request_kwargs.get("model", ""),
                session_id="",
                event_id="",
                captured_at=datetime.now(UTC).isoformat(),
                input=request_kwargs.get("input"),
            )
        except Exception as exc:
            log_fault(_log, "read a call's content; it is reported without it", exc)
            return None
