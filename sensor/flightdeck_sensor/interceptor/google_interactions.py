"""google-genai interceptor for the Interactions API: a class-level patch
of ``create``, ``get`` and ``cancel`` of the generated ``Interactions`` and
``AsyncInteractions``.

``client.interactions.create`` (``client.aio.interactions``) is written by
hand over a generated resource class in ``google.genai._gaos.interactions``.
An answer that stops at the per-request decode limit
(``status="requires_continuation"``) makes the public method send another
request, and Google bills each; it then returns them merged, their usage
summed. The generated ``create`` is one HTTP request, and the raw and
streaming views and Google ADK's interactions mode reach it too, so it is
the method patched: each request is one policy check, one ``pre_call`` and
one ``post_call``. The SDK's own retries happen inside it.

**Streams.** The caller always gets the SDK's own ``Stream`` /
``AsyncStream``. The SDK wraps it by replacing its ``generator`` attribute
(for errors, and to go on into the next request), so a stream of the
sensor's in its place would be read past. The sensor does the same: the
stream guard reads the original generator, and the stream's ``generator``
becomes one that reads the guard. ``close`` is shadowed likewise, as the
SDK does, because closing the stream closes no generator.

**What is recorded.** The original runs on a copy of the resource whose
``do_request`` keeps the response headers, and with content capture on the
request's bytes and the body of an answer that is not streamed (see
:class:`~flightdeck_sensor.providers.google_interactions.SentInteraction`).
The copy is the call's own.

**Views.** ``with_raw_response`` reads the body, so the call is metered
from its ``parse()``, which is local. A response whose body is unread (the
streaming view, a raw view of a stream) is metered as the caller parses or
closes it (see :mod:`flightdeck_sensor.interceptor.raw_views`), on the
SDK's own response object, whose ``parse`` and ``close`` are shadowed.

**Background runs.** A ``create`` with ``background=True`` returns before
there is an outcome. Its report waits in the session's
``pending_interactions`` for the ``get`` or ``cancel`` that returns the run
finished, or for the session's end (see :class:`_Pending`). Neither method
is a call of its own, and one that names no pending run goes straight to
the SDK.

``client.agents`` manages agent definitions and makes no model call; an
agent runs through ``interactions.create(agent=...)``. ``delete`` and the
WebSocket (``aio.interactions.connect``) are not patched.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import inspect
import logging
import time
import types
import weakref
from datetime import datetime
from typing import TYPE_CHECKING, Any

from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.interceptor import base, raw_views
from flightdeck_sensor.interceptor.google_genai import (
    _current_session,
    _installed,
    vertex_scope,
)
from flightdeck_sensor.interceptor.platform import (
    PLATFORM_GEMINI_API,
    PLATFORM_VERTEX,
    endpoint_of_url,
)
from flightdeck_sensor.providers._access import (
    UNREADABLE,
    ParsedRawResponse,
    response_message,
)
from flightdeck_sensor.providers._access import field as _field
from flightdeck_sensor.providers.google_interactions import (
    _RUNNING,
    InteractionsProvider,
    SentInteraction,
    _argument,
    _status,
    _without_content,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

    from flightdeck_sensor.core.session import Session

_log = logging.getLogger("flightdeck_sensor.interceptor.google_interactions")

_CREATE = "create"
_GET = "get"
_CANCEL = "cancel"
_METHODS = (_CREATE, _GET, _CANCEL)

# The background runs a session keeps waiting for their result. A run is
# kept until its result is read, with its request and its last answer when
# content is captured, and an application may never read one, so the number
# is bounded: at far more than one application has running at once.
MAX_PENDING_RUNS = 256

# What the report of a pending run reads of its arguments. The rest is not
# kept: the ``input`` can carry images, and content capture stores the
# request as it was sent (see SentInteraction).
_KEPT_ARGUMENTS = ("model", "agent", "tools")

# The state of a run the ``deferred`` tier keeps for off-peak capacity, and
# that tier: such a run waits before it starts, for up to a day.
_QUEUED = "queued"
_DEFERRED_TIER = "deferred"

# Sentinel attribute on a patched class, holding the original method so
# unpatch can restore it.
_PATCHED_SENTINEL = "_flightdeck_patched"

# The header the SDK's raw and streaming views mark a request with
# (``_gaos/_version.py``) and removes before it is sent, and its values.
# Spelled out here so an SDK that renames it degrades to "not a view"; a
# layout test pins the spelling.
_MODE_HEADER = "x-google-genai-response-mode"
_MODE_RAW = "raw"
_MODE_STREAMING = "streaming"

# The arguments of ``create`` that are not fields of the request body. The
# SDK reads no body field given beside a ``request``.
_NOT_BODY = frozenset(
    {"request", "api_version", "extra_headers", "extra_query", "extra_body", "timeout"}
)

# Typed Any: the lanes that do not install google-genai type-check this
# module without it.
_module: Any
try:
    from google.genai._gaos import interactions as _imported_module

    _module = _imported_module
except ImportError:
    _module = None

_classes: tuple[tuple[Any, bool], ...] = ()
_stream_types: tuple[type, ...] = ()
if _module is not None:
    _found = [getattr(_module, name, None) for name in ("Interactions", "AsyncInteractions")]
    _streams = [getattr(_module, name, None) for name in ("Stream", "AsyncStream")]
    # Read from each class's own namespace, where the patch installs.
    if all(
        isinstance(c, type) and all(callable(vars(c).get(name)) for name in _METHODS)
        for c in _found
    ) and all(isinstance(s, type) for s in _streams):
        _classes = ((_found[0], False), (_found[1], True))
        _stream_types = tuple(s for s in _streams if isinstance(s, type))
    else:
        _log.warning(
            "this google-genai release lays out its Interactions API in a way the sensor "
            "does not know: calls of client.interactions are not metered"
        )


def _is_stream(value: Any) -> bool:
    return isinstance(value, _stream_types)


# ----- the request ----------------------------------------------------------


def _recording(resource: Any, session: Session) -> tuple[Any, SentInteraction]:
    """The object ``create`` runs on, a copy of ``resource`` that records
    what the call sends and receives, and that record; ``resource`` itself
    when it cannot be copied (the call is then stored without content)."""
    sent = SentInteraction()
    capture = session.config.capture_prompts

    def _request(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        if capture:
            with contextlib.suppress(Exception):
                # do_request(hook_ctx, request, ...)
                request = kwargs["request"] if "request" in kwargs else args[1]
                sent.request = request.content

    def _response(response: Any, kwargs: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            sent.headers = response.headers
            if capture and not kwargs.get("stream"):
                sent.body = response.text

    def do_request(*args: Any, **kwargs: Any) -> Any:
        _request(args, kwargs)
        response = resource.do_request(*args, **kwargs)
        _response(response, kwargs)
        return response

    async def do_request_async(*args: Any, **kwargs: Any) -> Any:
        _request(args, kwargs)
        response = await resource.do_request_async(*args, **kwargs)
        _response(response, kwargs)
        return response

    try:
        view = copy.copy(resource)
        if hasattr(resource, "do_request_async"):
            view.do_request_async = do_request_async
        else:
            view.do_request = do_request
    except Exception as exc:
        log_fault(
            _log,
            "record a Gemini interaction's request; the call is stored without its content",
            exc,
        )
        return resource, sent
    return view, sent


def _provider_for(resource: Any, session: Session, sent: SentInteraction) -> InteractionsProvider:
    """The provider of a call through ``resource``, whose configuration
    names the endpoint as its base URL and, for Vertex AI, the location in
    the path under it (``v1beta1/projects/<id>/locations/<location>``)."""
    base_url = path = None
    with contextlib.suppress(Exception):
        base_url = resource.sdk_configuration.get_server_details()[0]
        path = resource.sdk_configuration.globals.api_version
    endpoint = endpoint_of_url(base_url, PLATFORM_GEMINI_API)
    location = path.partition("/locations/")[2] if isinstance(path, str) else None
    return InteractionsProvider(
        capture_prompts=session.config.capture_prompts,
        platform=endpoint.platform,
        local=endpoint.local,
        inference_scope=vertex_scope(location) if endpoint.platform == PLATFORM_VERTEX else None,
        sent=sent,
    )


def _with_model(request: Any, model: str) -> Any:
    """A copy of a ``request`` argument (an object or a dict) whose body
    names ``model``."""

    def _set(target: Any, name: str, value: Any) -> Any:
        if isinstance(target, dict):
            return {**target, name: value}
        return target.model_copy(update={name: value})

    return _set(request, "body", _set(_field(request, "body"), "model", model))


def _metered(kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The arguments the call is policed and reported by, and those the SDK
    ignores (body fields beside a ``request``)."""
    if _field(kwargs.get("request"), "body") is None:
        return kwargs, {}
    used = {name: value for name, value in kwargs.items() if name in _NOT_BODY}
    return used, {name: value for name, value in kwargs.items() if name not in used}


def _to_send(kwargs: dict[str, Any], ignored: dict[str, Any]) -> dict[str, Any]:
    """The arguments the SDK is called with: a model the policy swapped in
    beside a ``request`` goes into its body."""
    if _field(kwargs.get("request"), "body") is not None and "model" in kwargs:
        kwargs = dict(kwargs)
        kwargs["request"] = _with_model(kwargs["request"], kwargs.pop("model"))
    return {**ignored, **kwargs}


def _view_mode(kwargs: dict[str, Any]) -> str | None:
    """``raw`` or ``streaming`` for a call made through one of the SDK's
    views, else ``None``."""
    headers = kwargs.get("extra_headers")
    with contextlib.suppress(Exception):
        for name, value in dict(headers or {}).items():
            if name.lower() == _MODE_HEADER and value in (_MODE_RAW, _MODE_STREAMING):
                return str(value)
    return None


# ----- background runs ------------------------------------------------------


def _moment(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) else None


class _Pending:
    """A background run whose ``create`` was answered before it finished:
    what its ``post_call`` needs, held in the session's
    ``pending_interactions`` under the run's id until the application reads
    the result."""

    def __init__(
        self,
        run_id: str,
        session: Session,
        provider: InteractionsProvider,
        kwargs: dict[str, Any],
        settle: base.Settle,
        sent_at: float,
        interaction: Any,
    ) -> None:
        self.run_id = run_id
        self._session = session
        self._provider = provider
        # The run's error can quote the rest too, its environment for one.
        self._kwargs = base.kept_of(
            kwargs,
            {name: _argument(kwargs, name) for name in _KEPT_ARGUMENTS},
            capturing=session.config.capture_prompts,
        )
        self._report = settle
        self._sent_at = sent_at
        self._created = _moment(_field(interaction, "created"))
        self._waits_its_turn = _DEFERRED_TIER in (
            _argument(kwargs, "service_tier"),
            _field(interaction, "service_tier"),
        )
        # The sub-agent scope the ``create`` was made in; the report runs in
        # it, whichever code reads the result.
        self._scope = session.context_scope()
        self._saw(interaction, provider._interaction)

    def _saw(self, interaction: Any, sent: SentInteraction) -> None:
        if _status(interaction) == _QUEUED:
            self._waits_its_turn = True
        if not self._session.config.capture_prompts:
            interaction = _without_content(interaction)
        # One assignment: two threads may poll the same run.
        self._last = (interaction, sent)

    def _latency_ms(self, interaction: Any) -> int | None:
        """How long the run took, or ``None`` when Google's times do not
        tell it believably. They are whole seconds, and the finished
        answer's own ``created`` is the moment it finished, so the run's
        start is the ``created`` its ``create`` answered with."""
        finished = _moment(_field(interaction, "updated"))
        if self._waits_its_turn or self._created is None or finished is None:
            return None
        try:
            took = (finished - self._created).total_seconds()
        except TypeError:  # one names a time zone, the other none
            return None
        return int(took * 1000) if 0 < took <= time.monotonic() - self._sent_at else None

    def accumulator(self) -> Any:
        """What assembles the run's event stream, as for a ``create``."""
        return self._provider.stream_accumulator(None, self._kwargs)

    def observe(self, interaction: Any, sent: SentInteraction, *, needs_usage: bool) -> None:
        """Take in an answer of ``get`` or ``cancel``, and report the run
        when it says the run finished. With ``needs_usage`` (a cancel, whose
        state Google says can lag) a finished answer without usage is only
        remembered. Never raises."""
        try:
            status = _status(interaction)
            if status is None:
                return
            running = status in _RUNNING
            if running and _status(self._last[0]) not in _RUNNING:
                return  # it lags behind a cancel's answer
            self._saw(interaction, sent)
            if running or (needs_usage and self._provider.extract_usage(interaction).total == 0):
                return
            latency_ms = self._latency_ms(interaction)
            if _forget(self._session, self):
                self._settle(interaction, sent, latency_ms)
        except Exception as exc:
            log_fault(_log, "read a background interaction's answer", exc, level=logging.DEBUG)

    def _settle_now(self) -> None:
        """Report a run whose result was never read by its last answer,
        which has no usage, so on the estimate. The caller has taken it out
        of the pending ones."""
        self._settle(*self._last, None)

    @base.in_own_scope
    def _settle(self, interaction: Any, sent: SentInteraction, latency_ms: int | None) -> None:
        recorded = self._provider._interaction
        recorded.headers, recorded.body = sent.headers, sent.body
        try:
            self._report(self._kwargs, interaction, latency_ms)
        except Exception as exc:
            log_fault(_log, "post a background interaction's post_call", exc)


def _hold(
    session: Session,
    provider: InteractionsProvider,
    kwargs: dict[str, Any],
    sent_at: float,
    answer: Any,
    settle: base.Settle,
) -> bool:
    """Keep a call whose ``answer`` is a run that has not finished pending;
    false for any other answer, which is the call's outcome."""
    interaction = response_message(answer)
    run_id = _field(interaction, "id")
    if _status(interaction) not in _RUNNING or not isinstance(run_id, str) or not run_id:
        return False
    run = _Pending(run_id, session, provider, kwargs, settle, sent_at, interaction)
    pushed_out = None
    with session.open_stream_guards_lock:
        pending = session.pending_interactions
        pending[run_id] = run
        if len(pending) > MAX_PENDING_RUNS:
            _, pushed_out = pending.popitem(last=False)
    if pushed_out is not None:
        pushed_out._settle_now()
    return True


def _pending_run(session: Session, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """The pending run a ``get(id)`` or ``cancel(id)`` names, or ``None``."""
    run_id = args[0] if args else kwargs.get("id")
    if not isinstance(run_id, str):
        return None
    with session.open_stream_guards_lock:
        return session.pending_interactions.get(run_id)


def _forget(session: Session, run: _Pending) -> bool:
    """Take ``run`` out of the pending ones; false when another thread, or
    the session's end, already has: only who takes it out reports it."""
    with session.open_stream_guards_lock:
        pending = session.pending_interactions
        if pending.get(run.run_id) is not run:
            return False
        del pending[run.run_id]
    return True


class _Reading:
    """One ``get`` or ``cancel`` of a pending run: takes in the answer in
    whichever form the caller asked for it."""

    def __init__(self, run: _Pending, sent: SentInteraction, kwargs: dict[str, Any], name: str):
        self._run = run
        self._sent = sent
        self._needs_usage = name == _CANCEL
        self._mode = _view_mode(kwargs)
        self._streams = bool(kwargs.get("stream"))

    @property
    def body_read(self) -> bool:
        """Whether the answer is a raw view's whose body is read, so that
        its ``parse()`` is local."""
        return self._mode == _MODE_RAW and not self._streams

    def take(self, answer: Any) -> None:
        """Take in what the SDK returned, or what its ``parse()`` did."""
        if _is_stream(answer):
            self._watch(answer)
        elif self._mode is None or self.body_read:
            self._run.observe(answer, self._sent, needs_usage=self._needs_usage)
        else:
            self._shadow_parse(answer)

    def _parsed(self, value: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        """Take in what the caller's ``parse()`` returned, unless it is of
        the caller's own type."""
        typed = raw_views._asked_for_type(args, kwargs)
        if _is_stream(value):
            with contextlib.suppress(Exception):
                self._watch(value)
        elif not typed:
            self._run.observe(value, self._sent, needs_usage=self._needs_usage)

    def _shadow_parse(self, response: Any) -> None:
        """Take in the answer as the caller parses ``response``, a view
        whose body is unread."""
        parse = response.parse
        if inspect.iscoroutinefunction(parse):

            async def parse_async(*args: Any, **kwargs: Any) -> Any:
                value = await parse(*args, **kwargs)
                self._parsed(value, args, kwargs)
                return value

            response.parse = parse_async
            return

        def parse_sync(*args: Any, **kwargs: Any) -> Any:
            value = parse(*args, **kwargs)
            self._parsed(value, args, kwargs)
            return value

        response.parse = parse_sync

    def _watch(self, stream: Any) -> None:
        """Have the SDK's ``stream`` report the run as its last event is
        read."""
        events, accumulator = stream.generator, self._run.accumulator()
        read = self._events_async if hasattr(stream, "__aiter__") else self._events
        stream.generator = read(events, accumulator)

    def _events(self, events: Iterator[Any], accumulator: Any) -> Iterator[Any]:
        for event in events:
            self._saw_event(accumulator, event)
            yield event

    async def _events_async(
        self, events: AsyncIterator[Any], accumulator: Any
    ) -> AsyncIterator[Any]:
        async for event in events:
            self._saw_event(accumulator, event)
            yield event

    def _saw_event(self, accumulator: Any, event: Any) -> None:
        with contextlib.suppress(Exception):
            accumulator.add(event)
            if self._run._provider.chunk_completes_stream(event):
                self._run.observe(accumulator.message(), self._sent, needs_usage=False)


def _reader_sync(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
    """The replacement of ``get`` or ``cancel``."""

    @functools.wraps(original)
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        session = _current_session()
        run = _pending_run(session, args, kwargs) if session is not None else None
        if session is None or run is None or not _installed(type(self), name, method):
            return original(self, *args, **kwargs)
        view, sent = _recording(self, session)
        answer = original(view, *args, **kwargs)
        with contextlib.suppress(Exception):
            reading = _Reading(run, sent, kwargs, name)
            reading.take(response_message(answer) if reading.body_read else answer)
        return answer

    return method


def _reader_async(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
    """Async counterpart of :func:`_reader_sync`."""

    @functools.wraps(original)
    async def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        session = _current_session()
        run = _pending_run(session, args, kwargs) if session is not None else None
        if session is None or run is None or not _installed(type(self), name, method):
            return await original(self, *args, **kwargs)
        view, sent = _recording(self, session)
        answer = await original(view, *args, **kwargs)
        with contextlib.suppress(Exception):
            reading = _Reading(run, sent, kwargs, name)
            # Local for a body that is read, and kept for the caller's own.
            reading.take(await answer.parse() if reading.body_read else answer)
        return answer

    return method


# ----- streams --------------------------------------------------------------


class _Events:
    """What the guard reads of an SDK stream: its events, from the
    generator the stream had, and the close of its HTTP response. It holds
    no reference to the stream, whose generator reads the guard."""

    def __init__(self, stream: Any) -> None:
        self._generator = stream.generator
        self._response = stream.response

    def __iter__(self) -> Iterator[Any]:
        return iter(self._generator)

    def close(self) -> None:
        self._response.close()


class _AsyncEvents:
    """Async counterpart of :class:`_Events`."""

    def __init__(self, stream: Any) -> None:
        self._generator = stream.generator
        self._response = stream.response

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._generator.__aiter__()  # type: ignore[no-any-return]

    async def close(self) -> None:
        await self._response.aclose()


def _events_of(answer: Any) -> Any:
    """What the guard reads of ``answer`` when it is an SDK stream; ``None``
    for a whole answer, and for a stream this release builds in a way the
    sensor does not know, which the caller then gets as it is."""
    if not _is_stream(answer):
        return None
    try:
        return _AsyncEvents(answer) if hasattr(answer, "__aiter__") else _Events(answer)
    except AttributeError as exc:
        log_fault(
            _log, "read an interaction's stream; the call is reported on its token estimate", exc
        )
        return None


def _settle_completed(guard: Any) -> None:
    """Settle ``guard`` once it has read the event that completes the
    answer, before the caller gets it: Google ADK runs the tools the answer
    asks for before it reads on, and the call would be reported after what
    they did, their time in its latency."""
    if guard._saw_terminal_chunk:
        guard.settle_closed()


# Neither generator settles the guard as it is closed: the collector closes
# the generator of an abandoned stream, and nothing may be settled inside a
# collection. It lets go of the guard, whose own finalizer queues the settle.
def _through(guard: Any) -> Iterator[Any]:
    for event in guard:
        _settle_completed(guard)
        yield event


async def _through_async(guard: Any) -> AsyncIterator[Any]:
    async for event in guard:
        _settle_completed(guard)
        yield event


def _settle(guard: Any) -> None:
    """Settle ``guard`` as its stream is closed; or queue that when a lock
    it takes is held. The SDK closes the later streams of an answer that
    took several requests from a generator's cleanup, which the collector
    can run in any thread, inside a critical section of the sensor too."""
    if guard._finalized:
        return
    if guard._session.settle_locks_free_now():
        guard.settle_closed()
    else:
        guard._defer_settle()


def _attach(stream: Any, guard: Any) -> None:
    """Have ``stream``, the SDK's, read through ``guard`` and settle it as
    it is closed. The stream is referenced weakly, so one the caller drops
    is collected at once, with the guard."""
    stream_ref = weakref.ref(stream)
    sdk_close = type(stream).close
    if hasattr(stream, "__aiter__"):

        async def _aclose() -> None:
            _settle(guard)
            if (open_stream := stream_ref()) is not None:
                await sdk_close(open_stream)

        stream.generator = _through_async(guard)
        stream.close = _aclose
        return

    def _close() -> None:
        _settle(guard)
        if (open_stream := stream_ref()) is not None:
            sdk_close(open_stream)

    stream.generator = _through(guard)
    stream.close = _close


def _handed_over(guard: Any, opened: list[Any]) -> Any:
    """What the caller of a streamed call gets: the SDK's stream
    (``opened``), read through ``guard``, else the answer as it came."""
    if opened:
        stream = opened.pop()
        _attach(stream, guard)
        return stream
    whole = guard.whole_response()
    return whole if whole is not None else guard._stream


# ----- views whose body is unread -------------------------------------------


class _SDKResponse:
    """An SDK response as it was before ``parse`` and ``close`` were
    shadowed on it."""

    def __init__(self, response: Any) -> None:
        self.parse = response.parse
        self.close = response.close
        self.headers = response.headers
        self.http_response = response.http_response


class _ViewCall(raw_views.DeferredCall):
    """A call made through a view, whose event stream stays the SDK's own
    object."""

    def __init__(self, *args: Any, asked_to_stream: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The arguments may name it inside a ``request``.
        self._asked_to_stream = asked_to_stream

    @property
    def streams(self) -> bool:
        return self._asked_to_stream

    def guard_stream(self, stream: Any) -> Any:
        if self._guard is None and not self._settled:
            events = _events_of(stream)
            if events is not None:
                _attach(stream, super().guard_stream(events))
        return stream

    def settle(self, parsed: Any, headers: Any, *, body_consumed: bool | None = None) -> None:
        if not self._settled and not self._asked_to_stream and self._held(parsed, headers):
            self._settled = True
            return
        super().settle(parsed, headers, body_consumed=body_consumed)

    @base.in_own_scope
    def _held(self, parsed: Any, headers: Any) -> bool:
        """Whether what the caller parsed is a background run that has not
        finished, whose report now waits for its result. In the request's
        scope, which the pending run keeps: another agent may parse it."""
        provider = self._provider
        if not isinstance(provider, InteractionsProvider):
            return False
        try:
            if _status(parsed) not in _RUNNING:
                return False
            answer = ParsedRawResponse(parsed, headers)
            later = base.settle_later(
                self._session,
                provider,
                answer,
                self._estimated,
                event_type=self._event_type,
                estimated_via=self._estimated_via,
            )
            return _hold(self._session, provider, self._call_kwargs, self._t0, answer, later)
        except Exception as exc:
            log_fault(
                _log,
                "hold a background interaction's report; reporting it now",
                exc,
                level=logging.DEBUG,
            )
            return False


def _hand_over(response: Any, call: raw_views.DeferredCall) -> Any:
    """The SDK's own response, whose ``parse`` and ``close`` settle the
    call. The object that does it lives as long as the response does, and
    reports a call whose response is dropped."""
    meter = raw_views.deferred_proxy(_SDKResponse(response), call)
    response.parse = meter.parse
    response.close = meter.close
    return response


def _send_view(
    real: Callable[..., Any],
    kwargs: dict[str, Any],
    session: Session,
    provider: InteractionsProvider,
    *,
    is_async: bool,
    streams: bool,
) -> Any:
    return raw_views.send_deferred(
        real,
        kwargs,
        session,
        provider,
        is_async=is_async,
        is_stream=_is_stream,
        make_call=functools.partial(_ViewCall, asked_to_stream=streams),
        hand_over=_hand_over,
    )


# ----- the patched method ---------------------------------------------------


class _Call:
    """One call of the patched method: the arguments it is metered by, how
    its answer arrives, and what carries it out."""

    def __init__(
        self, resource: Any, kwargs: dict[str, Any], session: Session, original: Any
    ) -> None:
        self.kwargs, self._ignored = _metered(kwargs)
        self.mode = _view_mode(kwargs)
        # Anything truthy: a call that gets a whole answer back is reported
        # as a plain one (see base's whole_response).
        self.streams = bool(_argument(self.kwargs, "stream"))
        view, sent = _recording(resource, session)
        self.provider = _provider_for(resource, session, sent)
        self._session = session
        self._real = types.MethodType(original, view)
        self._sent_at = 0.0

    @property
    def body_unread(self) -> bool:
        return self.mode == _MODE_STREAMING or (self.mode == _MODE_RAW and self.streams)

    def send(self, **kwargs: Any) -> Any:
        """The SDK's own ``create``; a coroutine on the async client."""
        self._sent_at = time.monotonic()
        return self._real(**_to_send(kwargs, self._ignored))

    def defer(self, kwargs: dict[str, Any], answer: Any, settle: base.Settle) -> bool:
        """Keep a background run pending (see :func:`_hold`)."""
        return _hold(self._session, self.provider, kwargs, self._sent_at, answer, settle)


def _patched_sync(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def create(self: Any, **kwargs: Any) -> Any:
        session = _current_session()
        if (
            session is None
            or base.outer_call_owns("google")
            or not _installed(type(self), _CREATE, create)
        ):
            return original(self, **kwargs)
        call = _Call(self, kwargs, session, original)
        if call.body_unread:
            return _send_view(
                call.send,
                call.kwargs,
                session,
                call.provider,
                is_async=False,
                streams=call.streams,
            )
        if not call.streams:
            return base.call(call.send, call.kwargs, session, call.provider, defer=call.defer)
        opened: list[Any] = []

        def _open(**sent_kwargs: Any) -> Any:
            answer = call.send(**sent_kwargs)
            events = _events_of(answer)
            if events is None:
                return answer
            opened.append(answer)
            return events

        guard = base.call_stream(_open, call.kwargs, session, call.provider).open()
        return _handed_over(guard, opened)

    return create


def _patched_async(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def create(self: Any, **kwargs: Any) -> Any:
        # Read when awaited, the moment the request goes out.
        session = _current_session()
        if (
            session is None
            or base.outer_call_owns("google")
            or not _installed(type(self), _CREATE, create)
        ):
            return await original(self, **kwargs)
        call = _Call(self, kwargs, session, original)
        if call.body_unread:
            return await _send_view(
                call.send,
                call.kwargs,
                session,
                call.provider,
                is_async=True,
                streams=call.streams,
            )
        opened: list[Any] = []
        if not call.streams:

            async def _send(**sent_kwargs: Any) -> Any:
                answer = await call.send(**sent_kwargs)
                if call.mode is None:
                    return answer
                # The raw view's parse() is a coroutine, which only this
                # place can await: the body is read, and the SDK keeps what
                # it parsed for the caller's own parse().
                opened.append(answer)
                try:
                    parsed = await answer.parse()
                except Exception:
                    parsed = UNREADABLE
                return ParsedRawResponse(parsed, answer.headers)

            answer = await base.call_async(
                _send, call.kwargs, session, call.provider, defer=call.defer
            )
            return opened.pop() if opened else answer

        async def _open(**sent_kwargs: Any) -> Any:
            answer = await call.send(**sent_kwargs)
            events = _events_of(answer)
            if events is None:
                return answer
            opened.append(answer)
            return events

        guard = await base.call_stream_async(_open, call.kwargs, session, call.provider).open()
        return _handed_over(guard, opened)

    return create


def is_patched() -> bool:
    """Whether the patch is installed."""
    return bool(_classes) and _PATCHED_SENTINEL in vars(_classes[0][0])


def patch_google_interactions(quiet: bool = False) -> None:
    """Replace ``create``, ``get`` and ``cancel`` on the generated
    ``Interactions`` and ``AsyncInteractions``. Idempotent; a silent no-op
    without them (a google-genai before 2.9, or none). Clients that exist
    already are covered from their next call, since the methods live on the
    class."""
    if not _classes:
        if not quiet:
            _log.debug("google-genai Interactions not available; skipping patch")
        return
    for cls, is_async in _classes:
        if _PATCHED_SENTINEL in vars(cls):
            continue
        originals = {name: vars(cls)[name] for name in _METHODS}
        setattr(cls, _PATCHED_SENTINEL, originals)
        for name, original in originals.items():
            if name == _CREATE:
                method = _patched_async(original) if is_async else _patched_sync(original)
            else:
                method = (_reader_async if is_async else _reader_sync)(name, original)
            setattr(cls, name, method)
            if not quiet:
                _log.info("Patched %s.%s", cls.__name__, name)


def unpatch_google_interactions() -> None:
    """Restore the original methods and remove the sentinel. Idempotent."""
    for cls, _is_async in _classes:
        originals = vars(cls).get(_PATCHED_SENTINEL)
        if not isinstance(originals, dict):
            continue
        for name, original in originals.items():
            setattr(cls, name, original)
        delattr(cls, _PATCHED_SENTINEL)
