"""OpenAI client proxy: intercepts chat.completions.create() / parse() /
stream() (on ``client.chat`` and on ``client.beta.chat``),
responses.create() / parse() / stream(), embeddings.create(), the legacy
completions.create(), and the ``with_raw_response`` and
``with_streaming_response`` views of those resources.

Two intercept paths exist for OpenAI clients (mirroring the Anthropic
interceptor):

1. **Class-level patching (recommended)** -- :func:`patch_openai_classes`
   mutates ``openai.OpenAI`` and ``openai.AsyncOpenAI`` in place,
   replacing four ``cached_property`` descriptors on each class:

   * ``chat`` → :class:`_OpenAIChatDescriptor` → :class:`SensorChat`
   * ``responses`` → :class:`_OpenAIResponsesDescriptor` →
     :class:`SensorResponses`
   * ``embeddings`` → :class:`_OpenAIEmbeddingsDescriptor` →
     :class:`SensorEmbeddings`
   * ``completions`` (the legacy endpoint) →
     :class:`_OpenAILegacyCompletionsDescriptor` →
     :class:`SensorLegacyCompletions`

   Each resource uses its own idempotency sentinel
   (``_flightdeck_patched`` for chat, ``_flightdeck_patched_responses``
   for responses, ``_flightdeck_patched_embeddings`` for embeddings,
   ``_flightdeck_patched_completions`` for legacy completions)
   so multiple resources on the same class can coexist. The chat
   sentinel keeps the historical attribute name for backward
   compatibility with :func:`flightdeck_sensor.wrap` which checks it
   to decide whether a client is already patched.

   On openai before 1.78 the client builds each resource in its
   constructor (``self.chat = resources.Chat(self)``) instead, so there
   is no ``cached_property`` to replace; each resource the client class
   declares gets a :class:`_OpenAIConstructedResourceDescriptor`, a data
   descriptor that keeps the SDK's resource in the instance ``__dict__``
   and hands out the same sensor proxy over it.
   Below openai 1.26 (:data:`_MIN_SDK_VERSION`) nothing is patched.
2. **Per-instance wrapping** via :class:`SensorOpenAI` and the public
   ``flightdeck_sensor.wrap()`` API.

Interception hierarchy for class-level patching::

    openai.OpenAI._flightdeck_patched              ← chat sentinel
    openai.OpenAI._flightdeck_patched_responses    ← responses sentinel
    openai.OpenAI._flightdeck_patched_embeddings   ← embeddings sentinel
    openai.OpenAI._flightdeck_patched_completions  ← legacy completions sentinel
    openai.OpenAI.chat                             ← _OpenAIChatDescriptor
    openai.OpenAI.responses                        ← _OpenAIResponsesDescriptor
    openai.OpenAI.embeddings                       ← _OpenAIEmbeddingsDescriptor
    openai.OpenAI.completions                      ← _OpenAILegacyCompletionsDescriptor
      └── on first __get__ of each:
            real = orig_descriptor.func(instance)  # raw resource
            wrapped = Sensor{Chat,Responses,Embeddings,LegacyCompletions}(real, ...)
            instance.__dict__[name] = wrapped
            return wrapped

Interception hierarchy for per-instance wrapping::

    SensorOpenAI (wraps openai.OpenAI or AsyncOpenAI)
      ├── @property chat      →  SensorChat
      │   ├── @property completions  →  SensorCompletions
      │   │   ├── create()           →  call(), call_async(), or call_stream();
      │   │   │                             through a view whose body is unread,
      │   │   │                             raw_views.send_deferred()
      │   │   ├── parse()            →  call() or call_async()
      │   │   ├── stream()           →  the SDK's own helper, its request sent
      │   │   │                         through create() above
      │   │   ├── with_raw_response  →  _SensorRawResponseWrapper
      │   │   │   ├── create() / parse()  →  call() or call_async();
      │   │   │   │                          stream=True deferred to parse()
      │   │   │   └── __getattr__    →  pass-through
      │   │   ├── with_streaming_response → the SDK's view over this proxy
      │   │   └── __getattr__        →  pass-through
      │   └── __getattr__    →  pass-through
      ├── @property responses →  SensorResponses (same shape: create(),
      │                          parse(), stream(), with_raw_response,
      │                          with_streaming_response)
      ├── @property completions → SensorLegacyCompletions (create(),
      │                           with_raw_response, with_streaming_response)
      ├── with_options()     →  new SensorOpenAI
      ├── with_raw_response  →  the SDK's client view over this proxy
      ├── with_streaming_response → the SDK's client view over this proxy
      └── __getattr__        →  pass-through

When ``stream=True`` and the caller did not ask for usage, adds
``stream_options={"include_usage": True}`` so OpenAI returns token usage
in a final chunk; the guard absorbs that chunk and takes the
``"usage": null`` the ask adds out of every chunk it hands on, so the
caller reads the chunks, with their set fields, as without the sensor.

A streamed provider request litellm's own request code sends through
the SDK while a litellm call is in flight goes through the litellm
request hook on the SDK's completion resources and on the client's
``post``, which litellm calls itself for some requests (see
``_litellm_hooked`` and ``_litellm_hooked_post``):
usage is asked for there when the body the SDK sends does not ask
(``extra_body`` merged over the arguments; an explicit
``include_usage: false`` is sent as ``true``), what the ask causes is
taken out of the SDK stream before litellm reads it, and the counts are
handed to the litellm call. The hook leaves every other SDK call as it is.

The SDK's raw and streaming views (``with_raw_response`` /
``with_streaming_response``, on a resource or on the client) mark their
requests with the ``X-Stainless-Raw-Response`` header. A view call whose
body is unread when the caller gets the response -- every streaming-view
call, and a raw-view call with ``stream=True`` -- is metered when the
caller parses it (see :mod:`flightdeck_sensor.interceptor.raw_views`); a
parsed event stream goes to the stream guard.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import inspect
import json
import logging
import sys
import time
import types
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from flightdeck_sensor.core.errors import classify_stop_reason
from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.core.types import EventType
from flightdeck_sensor.interceptor import _litellm_requests, base, raw_views
from flightdeck_sensor.interceptor.platform import PLATFORM_OPENAI, endpoint_of
from flightdeck_sensor.providers._access import is_raw_stream
from flightdeck_sensor.providers.openai import OpenAIProvider, helper_stream_accumulator

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from types import EllipsisType

    from flightdeck_sensor.core.session import Session
    from flightdeck_sensor.core.types import SubagentScope

_log = logging.getLogger("flightdeck_sensor.interceptor.openai")


# ----------------------------------------------------------------------
# Captured class references
# ----------------------------------------------------------------------
#
# Captured at module import time, BEFORE patch() can run, so isinstance()
# checks below survive any later mutation. See the matching block in
# interceptor/anthropic.py for the rationale.

# The lowest SDK release the sensor supports: the first whose chat
# ``create`` takes ``stream_options``, which the sensor adds to every
# streamed chat call so the last chunk carries the usage. On an older SDK
# that call would raise ``TypeError`` in the caller's code, so the sensor
# leaves the SDK alone there and says so once, at import, rather than
# break streaming. CI runs the OpenAI tests against this release.
_MIN_SDK_VERSION = "1.26"


def _chat_create_takes_stream_options(module: Any) -> bool:
    """Whether the installed SDK's chat ``create`` accepts
    ``stream_options`` (openai 1.26 and later)."""
    try:
        completions = module.resources.chat.Completions
        return "stream_options" in inspect.signature(completions.create).parameters
    except (AttributeError, TypeError, ValueError):
        return False


try:
    import openai as _openai_module

    _OrigOpenAI: type | None = _openai_module.OpenAI
    _OrigAsyncOpenAI: type | None = _openai_module.AsyncOpenAI
    _OPENAI_AVAILABLE = True
except ImportError:
    _openai_module = None  # type: ignore[assignment]
    _OrigOpenAI = None
    _OrigAsyncOpenAI = None
    _OPENAI_AVAILABLE = False

if _OPENAI_AVAILABLE and not _chat_create_takes_stream_options(_openai_module):
    _log.warning(
        "openai %s is older than the sensor supports (needs openai>=%s): "
        "OpenAI calls are not metered",
        getattr(_openai_module, "__version__", "?"),
        _MIN_SDK_VERSION,
    )
    _OrigOpenAI = None
    _OrigAsyncOpenAI = None
    _OPENAI_AVAILABLE = False

# ``client.beta`` is the SDK's ``Beta`` / ``AsyncBeta`` resource. Its own
# ``chat`` cached_property hands out a separate ``Chat`` resource, which
# the client's ``chat`` descriptor never sees, so it is patched on its
# own. From openai 1.92 it is the same ``Chat`` class as ``client.chat``;
# from 1.40 to 1.91 it is a beta ``Chat`` whose ``completions`` carry only
# ``parse`` and ``stream``. An SDK without the module, or whose ``Beta``
# has no ``chat``, is left alone.
try:
    from openai.resources.beta import AsyncBeta as _OrigAsyncBeta
    from openai.resources.beta import Beta as _OrigBeta
except ImportError:
    _OrigBeta = None  # type: ignore[assignment,misc]
    _OrigAsyncBeta = None  # type: ignore[assignment,misc]


def _provider_for(client: Any, session: Session) -> OpenAIProvider:
    """An OpenAI provider for a client, attributed to the endpoint the
    client talks to (``openai``, ``azure``, or the host of an
    OpenAI-compatible server; see
    :func:`flightdeck_sensor.interceptor.platform.endpoint_of`)."""
    endpoint = endpoint_of(client, PLATFORM_OPENAI)
    return OpenAIProvider(
        capture_prompts=session.config.capture_prompts,
        platform=endpoint.platform,
        local=endpoint.local,
    )


def _is_async_client(client: Any) -> bool:
    """Detect async OpenAI client using the captured class reference."""
    if _OrigAsyncOpenAI is None:
        return False
    return isinstance(client, _OrigAsyncOpenAI)


def _billed_completion_of(exc: BaseException) -> Any | None:
    """The completion a parse failure carries, when the provider answered.

    ``chat.completions.parse()`` raises ``LengthFinishReasonError`` after
    the provider answered with HTTP 200 and billed the call: the output
    hit the caller's ``max_tokens`` before the structured output was
    complete. The exception carries that completion, usage included.
    ``ContentFilterFinishReasonError`` and a schema failure carry none.
    Never raises.
    """
    with contextlib.suppress(Exception):
        return getattr(exc, "completion", None)
    return None


class _CarriedCompletion:
    """A completion a parse failure carries, metered with the HTTP
    response it came from: ``headers`` are the response's own (request
    id, rate limits), never a field the provider's body might hold under
    that name; every other attribute is the completion's."""

    def __init__(self, completion: Any, headers: Any) -> None:
        self._completion = completion
        self.headers = headers

    def model_dump(self, **kwargs: Any) -> Any:
        return self._completion.model_dump(**kwargs)

    def __getattr__(self, name: str) -> Any:
        # Single-underscore names are forwarded on purpose: the SDK stamps
        # the request id on the completion as ``_request_id``.
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._completion, name)


class _AnsweredBody(types.SimpleNamespace):
    """The JSON body of a raw response whose parse failed, read as the
    message: its fields as attributes, the response ``headers`` beside
    them, and the body itself as the stored content."""

    def model_dump(self, **_kwargs: Any) -> dict[str, Any]:
        return {key: value for key, value in vars(self).items() if key != "headers"}


def _answered_body(raw: Any) -> Any | None:
    """The provider's answer behind a raw response whose parse failed, as
    a plain object the intercept can meter: the JSON body's fields
    (``usage``, ``model``, ``choices`` / ``output``) plus the response
    ``headers``. ``None`` when the body is not a JSON object. A body key
    named ``headers`` would collide with that attribute and is dropped.
    Never raises."""
    try:
        body = json.loads(raw.text)
        if not isinstance(body, dict):
            return None
        fields = {key: value for key, value in body.items() if key != "headers"}
        return _AnsweredBody(**fields, headers=getattr(raw, "headers", None))
    except Exception:
        return None


def _stop_reason_already_reported(provider: OpenAIProvider, answer: Any) -> bool:
    """Whether the post_call built from ``answer`` filed its own llm_error
    for a stop reason that means the call failed. Never raises."""
    try:
        reason = provider.response_stop_reason(answer)
        return classify_stop_reason(reason, provider=provider.name) is not None
    except Exception:
        return False


class _ParseOutcome:
    """What a wrapped ``parse()`` call kept aside for the intercept's
    caller: the exception a billed-but-failed parse raised (reported as
    the ``llm_error`` once the ``post_call`` is out) and the raw
    response, which the raw-response path's caller still receives.
    ``unreadable`` is the parse exception of a raw response whose answer
    could not be read at all; it raises through the intercept (which
    reports the ``llm_error`` alone) and the raw-response caller still
    gets ``raw``. ``child`` is the one the call was counted on, which the
    ``llm_error`` is built on too (``...``: nothing was counted), and
    ``call_kwargs`` the arguments it was reported with: an iterator among
    the caller's is used up by then."""

    def __init__(self, kwargs: dict[str, Any]) -> None:
        self.call_kwargs = kwargs
        self.exc: BaseException | None = None
        self.raw: Any | None = None
        self.unreadable: BaseException | None = None
        self.child: SubagentScope | None | EllipsisType = ...

    def counted_on(self, child: SubagentScope | None) -> None:
        self.child = child

    def note_arguments(
        self, call_kwargs: dict[str, Any], _answer: Any, _settle: base.Settle
    ) -> bool:
        """A :data:`base.Defer` that takes no report over."""
        self.call_kwargs = call_kwargs
        return False


def _call_parse(
    real_fn: Any,
    kwargs: dict[str, Any],
    session: Session,
    provider: OpenAIProvider,
    *,
    is_async: bool,
    return_raw: bool,
) -> Any:
    """Run a raw-response ``parse`` closure through the non-streaming
    intercept, parsing the response eagerly.

    ``parse()`` never streams: the SDK posts with ``stream=False`` and
    parses the completion into the caller's ``response_format`` /
    ``text_format`` type. ``real_fn`` is the SDK's raw-response closure
    for it, so the response reaches the sensor before the SDK parses it;
    the parse runs here, and the SDK caches a successful one.

    A call the provider answered (HTTP 200) and billed, but that still
    failed for the caller, is reported as both: the ``post_call`` built
    from the provider's answer (usage, model, its tool calls) and then
    the ``llm_error`` (``http_status`` 200, terminal). To get the
    ``post_call`` first, the wrapped ``real_fn`` hands that answer to the
    intercept as the response and keeps the exception aside; the error
    is emitted once the intercept has returned. The answer is the
    completion the exception carries (``LengthFinishReasonError``) or
    else the HTTP body (``ContentFilterFinishReasonError``, a schema
    failure). When neither can be read (a 200 whose body is not a JSON
    object) the exception raises through the intercept, which reports
    the ``llm_error`` alone: a failed parse never lands as a
    success-looking ``post_call``. The raw-response caller still gets
    the raw response in that case, as from the SDK.

    With ``return_raw`` the caller gets the raw response, as from the
    SDK's ``with_raw_response.parse()``, and its own ``.parse()`` raises
    as it would without the sensor; otherwise the caller gets the parsed
    object, or the SDK's exception, as from the plain ``parse()``.
    """
    outcome = _ParseOutcome(kwargs)

    def _answered(response: Any) -> Any:
        """What the intercept meters for a raw response: its parsed
        form, or when parsing fails, the provider's answer."""
        try:
            parsed = response.parse()
        except Exception as exc:
            answer = _billed_completion_of(exc)
            if answer is not None:
                answer = _CarriedCompletion(answer, getattr(response, "headers", None))
            else:
                answer = _answered_body(response)
            if answer is None:
                if return_raw:
                    outcome.raw = response
                    outcome.unreadable = exc
                raise
            outcome.exc = exc
            outcome.raw = response
            return answer
        return response if return_raw else parsed

    def _failed(exc: Exception) -> Any:
        """The answer a failed call still carries, or re-raise."""
        completion = _billed_completion_of(exc)
        if completion is None:
            raise exc
        outcome.exc = exc
        return completion

    def _finish(response: Any, t0: float) -> Any:
        if outcome.exc is None:
            return response
        latency_ms = int((time.monotonic() - t0) * 1000)
        # ``response`` is the answer the post_call was built from. When its
        # own stop reason already filed the llm_error (openai 3.x hands a
        # content-filtered completion to ContentFilterFinishReasonError, so
        # the post_call sees finish_reason content_filter), the exception
        # is the same failure and is not reported a second time.
        if not _stop_reason_already_reported(provider, response):
            base._emit_error(
                session, provider, outcome.exc, latency_ms, outcome.call_kwargs, child=outcome.child
            )
        if return_raw:
            return outcome.raw
        raise outcome.exc

    if is_async:

        async def _wrapped_async(**call_kwargs: Any) -> Any:
            try:
                return _answered(await real_fn(**call_kwargs))
            except Exception as exc:
                return _failed(exc)

        async def _async_parse() -> Any:
            t0 = time.monotonic()
            # One scope for the call and the error reported after it.
            with session.pinned_scope():
                try:
                    response = await base.call_async(
                        _wrapped_async,
                        kwargs,
                        session,
                        provider,
                        counted_on=outcome.counted_on,
                        defer=outcome.note_arguments,
                    )
                except Exception as exc:
                    if outcome.unreadable is not None and exc is outcome.unreadable:
                        return outcome.raw
                    raise
                return _finish(response, t0)

        return _async_parse()

    def _wrapped(**call_kwargs: Any) -> Any:
        try:
            return _answered(real_fn(**call_kwargs))
        except Exception as exc:
            return _failed(exc)

    t0 = time.monotonic()
    with session.pinned_scope():
        try:
            response = base.call(
                _wrapped,
                kwargs,
                session,
                provider,
                counted_on=outcome.counted_on,
                defer=outcome.note_arguments,
            )
        except Exception as exc:
            if outcome.unreadable is not None and exc is outcome.unreadable:
                return outcome.raw
            raise
        return _finish(response, t0)


def _parse_via_raw(
    resource: Any,
    kwargs: dict[str, Any],
    session: Session,
    provider: OpenAIProvider,
    *,
    is_async: bool,
) -> Any:
    """``parse()`` on a chat-completions or Responses resource, fetched
    through the resource's own raw-response closure so the sensor sees
    the response before the SDK parses it (see :func:`_call_parse`). The
    caller gets the parsed object, or the SDK's exception, exactly as
    from the plain ``parse()``. A resource that is itself a raw-response
    wrapper (a client reached through ``with_raw_response``) has no
    ``with_raw_response`` of its own; its caller asked for the raw
    response and gets it, as for ``create``."""
    raw_resource = getattr(resource, "with_raw_response", None)
    if raw_resource is None:
        return _call_parse(
            resource.parse, kwargs, session, provider, is_async=is_async, return_raw=True
        )
    return _call_parse(
        raw_resource.parse, kwargs, session, provider, is_async=is_async, return_raw=False
    )


def _is_sdk_stream(obj: Any) -> bool:
    """Whether a parsed view response is the SDK's event stream."""
    if _openai_module is None:
        return False
    return is_raw_stream(obj, (_openai_module.Stream, _openai_module.AsyncStream))


def _given(kwargs: dict[str, Any]) -> dict[str, Any]:
    """``kwargs`` without the SDK's not-given sentinels. The SDK's
    ``.stream()`` helpers pass every parameter of ``create`` explicitly,
    the unset ones as ``NOT_GIVEN`` / ``omit``; the request is the same
    without them, and the sensor must not meet them as request values
    (they are not JSON)."""
    sentinels = tuple(
        cls
        for cls in (
            getattr(_openai_module, "NotGiven", None),
            getattr(_openai_module, "Omit", None),
        )
        if isinstance(cls, type)
    )
    if not sentinels:
        return kwargs
    return {key: value for key, value in kwargs.items() if not isinstance(value, sentinels)}


class _HelperRequest:
    """``self`` for the SDK's own ``.stream()`` helper. The helper builds
    its request by calling ``self.create(..., stream=True)`` and wraps the
    raw stream it gets back in its event stream (``ChatCompletionStream``
    / ``ResponseStream``). Run with this object as ``self``, that call
    reaches the sensor proxy's ``create``, so the request takes the
    stream guard and the helper reads its raw events through the guard;
    the caller gets the SDK's own manager and event stream. A helper that
    builds its request through the client instead (openai 1.40 to 1.91's
    ``beta.chat.completions.stream()`` calls
    ``self._client.chat.completions.create``) gets a client whose
    ``chat.completions`` is this object, so on a ``wrap()``-built client,
    whose own ``chat`` is not patched, its request is metered too. Every
    other attribute (``retrieve`` for resuming a stored response) is the
    proxy's. The guards the helper opened are kept so the manager's exit
    can settle them. A request the proxy passed to the SDK untouched (the
    sensor was torn down by the time the manager sent it: a sync manager
    sends on entry) opened no guard, and the SDK's own stream it returns
    is left to the SDK's manager."""

    def __init__(self, proxy: Any) -> None:
        self._proxy = proxy
        self.guards: list[Any] = []

    def create(self, **kwargs: Any) -> Any:
        return self.send(self._proxy, kwargs)

    def send(self, proxy: Any, kwargs: dict[str, Any]) -> Any:
        """``proxy.create(**kwargs)``, keeping the guard it opens, if any.
        On an async client the request is awaited by the manager's entry,
        through :class:`_Opening`."""
        result = proxy.create(**_given(kwargs))
        if inspect.iscoroutine(result):
            return _Opening(result, self)
        self._keep(result)
        return result

    def _keep(self, opened: Any) -> None:
        if isinstance(opened, base._GuardCore):
            self.guards.append(opened)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._proxy, name)
        if name == _SDK_CLIENT_ATTR:
            return _HelperClient(self, value)
        return value


class _Opening:
    """The request an async ``.stream()`` manager awaits on entry: the
    proxy's ``create`` coroutine, awaited, keeping the guard it opens. Not
    a coroutine itself, so a manager the caller never enters leaves one
    coroutine unawaited (the proxy's ``create``), as the SDK's manager
    leaves one (its own ``create``), not two."""

    def __init__(self, request: Any, helper_request: _HelperRequest) -> None:
        self._request = request
        self._helper_request = helper_request

    def __await__(self) -> Any:
        opened = yield from self._request.__await__()
        self._helper_request._keep(opened)
        return opened


# The attribute an SDK resource holds its client under (``self._client``).
_SDK_CLIENT_ATTR = "_client"


class _HelperClient:
    """``self._client`` for an SDK ``.stream()`` helper run by the sensor
    (see :class:`_HelperRequest`). Its ``chat.completions.create`` is the
    client's own chat ``create`` metered by the sensor: the class patch's
    proxy when the client is patched, else a :class:`SensorCompletions`
    over the client's resource with the helper proxy's session and
    provider (a ``wrap()``-built client). The request is sent through the
    helper's request, so the manager's exit settles its guard. Under an
    outer interceptor's mark, or for a proxy that is not a chat proxy, it
    is the real client's ``chat``; everything else is the real client's."""

    def __init__(self, request: _HelperRequest, client: Any) -> None:
        self._request = request
        self._real = client

    @property
    def chat(self) -> Any:
        proxy = self._request._proxy
        if base.outer_call_owns("openai") or not isinstance(proxy, SensorCompletions):
            return self._real.chat
        completions = self._real.chat.completions
        if not isinstance(completions, SensorCompletions):
            completions = SensorCompletions(
                completions,
                proxy._session,
                proxy._provider,
                is_async=proxy._is_async,
                follow=proxy._follow,
            )
        request = self._request

        def _create(**kwargs: Any) -> Any:
            return request.send(completions, kwargs)

        return types.SimpleNamespace(completions=types.SimpleNamespace(create=_create))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _HelperStreamManager(base.HandedToCaller):
    """The SDK's ``.stream()`` manager, whose exit also settles the stream
    guard the helper read through. The SDK's exit closes the HTTP
    response, which the guard does not see; leaving it to the guard's
    finalizer would delay the post_call of a stream the caller left early
    until the next intercepted call. The guard's exit takes the same
    exception the caller's block raised, so a provider failure, an early
    exit and a full read are reported as on every other stream.

    The manager the caller gets has the SDK manager's protocol and name
    and nothing more (see :func:`_helper_manager`): ``with`` on a sync
    client's, ``async with`` on an async client's."""

    def __init__(self, manager: Any, request: _HelperRequest) -> None:
        self._manager = manager
        self._request = request

    def _stands_for(self) -> Any:
        return self._manager

    def _adopt(self, helper: Any) -> Any:
        """Point the guard at the helper's own assembly: the helper keeps
        the SDK's stream state for the events it reads through the guard,
        so the guard does not assemble them a second time. Done before
        the helper reads its first event."""
        for guard in self._request.guards:
            guard.use_accumulator(helper_stream_accumulator(helper))
        return helper

    def __getattr__(self, name: str) -> Any:
        # Private and dunder names stay local: the SDK manager's own are
        # name-mangled and read only by its own methods, and forwarding
        # ``_manager`` itself would recurse on a copy made without it.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._manager, name)


class _SyncHelperStreamManager(_HelperStreamManager):
    """A sync client's ``.stream()`` manager (``with``)."""

    def __enter__(self) -> Any:
        return self._adopt(self._manager.__enter__())

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        try:
            return self._manager.__exit__(exc_type, exc_val, exc_tb)
        finally:
            for guard in self._request.guards:
                guard.__exit__(exc_type, exc_val, exc_tb)


class _AsyncHelperStreamManager(_HelperStreamManager):
    """An async client's ``.stream()`` manager (``async with``)."""

    async def __aenter__(self) -> Any:
        return self._adopt(await self._manager.__aenter__())

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        try:
            return await self._manager.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            for guard in self._request.guards:
                await guard.__aexit__(exc_type, exc_val, exc_tb)


class _DualHelperStreamManager(_SyncHelperStreamManager, _AsyncHelperStreamManager):
    """A manager whose SDK class takes both ``with`` and ``async with``."""


def _helper_manager(manager: Any, request: _HelperRequest) -> Any:
    """The sensor's manager for the SDK's ``manager``: the protocol the
    SDK class has (``with``, ``async with``, both), named as that class,
    so introspection and the interpreter's errors (``async with`` on a
    sync manager) are as without the sensor."""
    sdk_type = type(manager)
    sync, async_ = hasattr(sdk_type, "__enter__"), hasattr(sdk_type, "__aenter__")
    wrapper: type = (
        _DualHelperStreamManager
        if sync and async_
        else _AsyncHelperStreamManager
        if async_
        else _SyncHelperStreamManager
        if sync
        else _HelperStreamManager
    )
    return base.named_like(wrapper, sdk_type)(manager, request)


def _helper_stream(proxy: Any, real: Any, kwargs: dict[str, Any]) -> Any:
    """``real.stream(**kwargs)`` with its request sent through ``proxy``
    (see :class:`_HelperRequest`). A resource whose class has no
    ``stream`` helper is called as it is."""
    helper = getattr(type(real), "stream", None)
    if not callable(helper):
        return real.stream(**kwargs)
    request = _HelperRequest(proxy)
    return _helper_manager(helper(request, **kwargs), request)


def _stream_options_for(kwargs: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    """A chat or legacy completions request with ``stream=True`` gets
    ``stream_options.include_usage`` (see :func:`_inject_stream_options`)
    and the guard hides the usage chunk from a caller who did not ask for
    it. Returns the kwargs to send and the guard's ``hide_chunk``."""
    if not kwargs.get("stream"):
        return kwargs, None
    call_kwargs, caller_asked_for_usage = _inject_stream_options(kwargs)
    return call_kwargs, (None if caller_asked_for_usage else _hide_asked_usage)


# The statuses a server answers a request it refuses for one of its
# arguments with.
_REFUSED_ARGUMENT_STATUSES = frozenset({400, 422})
_STREAM_OPTIONS = "stream_options"


class _UsageAsk:
    """The usage the sensor asks for on one streamed legacy completions
    call whose caller set no ``stream_options``, taken back when the
    server refuses the request: it may refuse it for carrying the field,
    and without the sensor the call would work. The request is then sent
    once more as the caller wrote it, and its answer, a stream or a
    refusal, is the call's, its chunks left as they come."""

    def __init__(self, create: Any, written: dict[str, Any], platform: str | None) -> None:
        self._create = create
        self._written = written  # the caller's arguments
        self._platform = platform
        self._taken_back = False

    def send(self, **kwargs: Any) -> Any:
        try:
            return self._create(**kwargs)
        except Exception as exc:
            again = self._as_written(exc, kwargs)
            if again is None:
                raise
        # Outside the handler: the caller's exception has no other behind it.
        return self._create(**again)

    async def asend(self, **kwargs: Any) -> Any:
        try:
            return await self._create(**kwargs)
        except Exception as exc:
            again = self._as_written(exc, kwargs)
            if again is None:
                raise
        return await self._create(**again)

    def hide_chunk(self, chunk: Any) -> bool:
        return not self._taken_back and _hide_asked_usage(chunk)

    def _as_written(self, refusal: Any, sent: dict[str, Any]) -> dict[str, Any] | None:
        """The arguments to send the refused request with again, without the
        ask, or None when ``refusal``, what the call raised, stands.
        OpenAI's own API takes the field, so there it counts only when the
        server's answer names it; another server may refuse the field
        without naming it."""
        if getattr(refusal, "status_code", None) not in _REFUSED_ARGUMENT_STATUSES:
            return None
        try:
            named = _STREAM_OPTIONS.encode() in refusal.response.content
            if self._platform == PLATFORM_OPENAI and not named:
                return None
            # From the body that went out: an iterator among the arguments
            # is used up by now.
            body = json.loads(refusal.request.content)
            again = {name: body.get(name, value) for name, value in sent.items()}
        except Exception as exc:
            log_fault(_log, "read a refused request to send it again; the refusal stands", exc)
            return None
        del again[_STREAM_OPTIONS]
        if _STREAM_OPTIONS in self._written:
            again[_STREAM_OPTIONS] = self._written[_STREAM_OPTIONS]  # None, or not given
        self._taken_back = True
        return again


class _CompletionsProxy(base.SessionProxy):
    """The ``create()`` path chat completions and legacy completions
    share: both stream their usage only when asked for it."""

    def _asking(self, kwargs: dict[str, Any], _provider: OpenAIProvider) -> tuple[Any, Any, Any]:
        """The function to send the request with, its arguments with the
        usage asked for on a stream, and the guard's ``hide_chunk``."""
        call_kwargs, hide_chunk = _stream_options_for(kwargs)
        return self._real.create, call_kwargs, hide_chunk

    def _create(self, kwargs: dict[str, Any], target: tuple[Session, OpenAIProvider] | None) -> Any:
        if target is None:
            return self._real.create(**kwargs)
        session, provider = target
        if raw_views.body_unread(kwargs):
            # A streaming-view call, or a raw-view call with stream=True:
            # metered when the caller parses the response.
            create, call_kwargs, hide_chunk = self._asking(kwargs, provider)
            return raw_views.send_deferred(
                create,
                call_kwargs,
                session,
                provider,
                is_async=self._is_async,
                is_stream=_is_sdk_stream,
                hide_chunk=hide_chunk,
            )
        if kwargs.get("stream"):
            # A caller who did not ask for usage gets the stream exactly as
            # it would be without the sensor; the guard keeps the usage.
            create, call_kwargs, hide_chunk = self._asking(kwargs, provider)
            if self._is_async:
                # Native ``AsyncOpenAI.chat.completions.create(stream=
                # True)`` returns a coroutine that resolves to an
                # ``AsyncStream``, so the guarded call is wrapped in a
                # coroutine too; returning the guard synchronously would
                # make ``await client.chat.completions.create(stream=
                # True)`` raise ``TypeError: GuardedAsyncStream object
                # can't be awaited``.
                async def _async_stream_create() -> base.GuardedAsyncStream:
                    guard = base.call_stream_async(
                        create,
                        call_kwargs,
                        session,
                        provider,
                        hide_chunk=hide_chunk,
                    )
                    # Opened eagerly so provider errors surface at the
                    # awaited create(), as on the unguarded SDK.
                    return await guard.open()

                return _async_stream_create()
            return base.call_stream(
                create,
                call_kwargs,
                session,
                provider,
                hide_chunk=hide_chunk,
            ).open()

        real_fn = self._real.create
        if self._is_async:
            return base.call_async(real_fn, kwargs, session, provider)
        return base.call(real_fn, kwargs, session, provider)


class SensorCompletions(_CompletionsProxy):
    """Proxy for ``chat.completions`` -- intercepts ``create()``."""

    @base.SDKMethod
    def create(self, **kwargs: Any) -> Any:
        """Intercept chat.completions.create().

        When ``stream=True``, injects ``stream_options`` so OpenAI includes
        token usage in the final streaming chunk.

        Async streaming is supported via
        :func:`base.call_stream_async`. Sync and async streaming go through
        guarded wrappers that measure TTFT, chunk count, and abort
        reasons. A following async proxy resolves its session when the
        call is awaited (see :meth:`base.SessionProxy._call`).
        """
        return self._call(self._create, kwargs, self._real.create)

    @base.SDKMethod
    def parse(self, **kwargs: Any) -> Any:
        """Intercept chat.completions.parse() (structured outputs).

        Same pre/post intercept as a non-streaming ``create()``; the
        returned ``ParsedChatCompletion`` carries the usual ``usage`` and
        the request id the SDK stamps on it. A completion the provider
        billed but the SDK could not parse (``LengthFinishReasonError``,
        ``ContentFilterFinishReasonError``, a schema failure) lands as a
        ``post_call`` followed by the ``llm_error``; see
        :func:`_call_parse`.
        """
        return self._call(self._parse, kwargs, self._real.parse)

    def _parse(self, kwargs: dict[str, Any], target: tuple[Session, OpenAIProvider] | None) -> Any:
        if target is None:
            return self._real.parse(**kwargs)
        session, provider = target
        return _view_aware_parse(self._real, kwargs, session, provider, is_async=self._is_async)

    @base.SDKMethod
    def stream(self, **kwargs: Any) -> Any:
        """Intercept chat.completions.stream(): the SDK's own helper,
        whose request goes through :meth:`create` with ``stream=True`` and
        so takes the stream guard. The caller gets the SDK's manager and
        ``ChatCompletionStream`` (its events, ``get_final_completion()``
        and ``current_completion_snapshot`` unchanged). The request goes
        out on entry and finds its session then (see
        :meth:`base.SessionProxy._sends_later_to_follow`)."""
        if self._target() is None and not self._sends_later_to_follow():
            return self._real.stream(**kwargs)
        return _helper_stream(self, self._real, kwargs)

    @property
    def with_streaming_response(self) -> Any:
        """The SDK's streaming view built over this proxy: its ``create``
        and ``parse`` reach this proxy with the view's header and are
        metered when the caller parses the response."""
        return type(self._real.with_streaming_response)(self)

    @property
    def with_raw_response(self) -> _SensorRawResponseWrapper:
        """Return an intercept wrapper for ``chat.completions.with_raw_response``.

        ``langchain-openai`` (1.x) uses
        ``self.client.with_raw_response.create(**payload)`` to drive
        every chat call -- where ``self.client`` is the chat.completions
        resource (which the sensor's class-level patch wraps as a
        SensorCompletions). Without this property, ``__getattr__`` would
        fall through to ``self._real.with_raw_response``, which is the
        cached_property on the underlying real ``Completions`` and
        returns ``CompletionsWithRawResponse(real_completions)``. That
        wrapper captures ``real_completions.create`` (the unwrapped
        bound method) at construction time via
        ``_legacy_response.to_raw_response_wrapper``, so subsequent
        ``.create()`` calls bypass the sensor pipeline entirely.

        The override here returns a small wrapper class whose
        ``.create()`` and ``.parse()`` run the sensor pre/post intercept
        around the captured raw-response closures. The closures still
        inject the ``X-Stainless-Raw-Response`` header so the framework
        gets the same return shape it expects (``LegacyAPIResponse``).
        """
        return _SensorRawResponseWrapper(
            self._real.with_raw_response,
            self._session,
            self._provider,
            is_async=self._is_async,
            chat=True,
            follow=self._follow,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _view_aware_parse(
    real: Any,
    kwargs: dict[str, Any],
    session: Session,
    provider: OpenAIProvider,
    *,
    is_async: bool,
) -> Any:
    """``parse()`` on a chat-completions or Responses resource. Through
    the streaming view (whose body is unread) it is metered when the
    caller parses the response; through a client-level raw view the
    caller gets the raw response, metered as the resource's own
    ``with_raw_response.parse()`` is; otherwise see
    :func:`_parse_via_raw`."""
    mode = raw_views.raw_response_mode(kwargs)
    if mode == raw_views.RAW_MODE_STREAM:
        return raw_views.send_deferred(
            real.parse, kwargs, session, provider, is_async=is_async, is_stream=_is_sdk_stream
        )
    if mode in raw_views.RAW_MODES_READ:
        return _call_parse(
            real.parse, kwargs, session, provider, is_async=is_async, return_raw=True
        )
    return _parse_via_raw(real, kwargs, session, provider, is_async=is_async)


class _SensorRawResponseWrapper(base.SessionProxy):
    """Sensor proxy for the SDK's ``*WithRawResponse`` resource wrappers
    (``CompletionsWithRawResponse`` on the langchain-openai path,
    ``ResponsesWithRawResponse``, and their async counterparts).

    Wraps the SDK's raw-response wrapper instance and runs the sensor's
    pre/post intercept around its ``create`` and ``parse`` closures. Each
    closure is the result of ``_legacy_response.to_raw_response_wrapper``
    over the real bound method -- treating it as the ``real_fn`` passed
    into ``base.call`` / ``base.call_async`` produces the same intercept
    behavior the direct ``create()`` path provides, while preserving the
    SDK's raw-response return shape (``LegacyAPIResponse``), whose
    headers carry the rate-limit and request-id metadata.

    Pass-through ``__getattr__`` delegates ``.retrieve``, ``.update``,
    ``.list``, ``.delete``, ``.cancel`` etc to the underlying SDK wrapper
    unchanged: ``create`` and ``parse`` are the methods that make an LLM
    call worth metering.
    """

    def __init__(
        self,
        real_wrapper: Any,
        session: Session,
        provider: OpenAIProvider,
        *,
        is_async: bool = False,
        chat: bool = False,
        follow: base.FollowSession | None = None,
    ) -> None:
        super().__init__(real_wrapper, session, provider, is_async=is_async, follow=follow)
        # Chat streams need stream_options.include_usage to carry usage;
        # Responses streams carry it on their terminal event.
        self._chat = chat

    @base.SDKMethod
    def create(self, **kwargs: Any) -> Any:
        """Intercept the raw-response create closure with the sensor pipeline.

        With ``stream=True`` the body is the event stream, unread when the
        caller gets the raw response: the call is metered when the caller
        parses it, and the parsed stream takes the stream guard (see
        :mod:`flightdeck_sensor.interceptor.raw_views`). langchain-openai
        takes this path with ``include_response_headers=True``.
        """
        return self._call(self._create, kwargs, self._real.create)

    def _create(self, kwargs: dict[str, Any], target: tuple[Session, OpenAIProvider] | None) -> Any:
        real_fn = self._real.create
        if target is None:
            return real_fn(**kwargs)
        session, provider = target
        if kwargs.get("stream"):
            call_kwargs, hide_chunk = _stream_options_for(kwargs) if self._chat else (kwargs, None)
            return raw_views.send_deferred(
                real_fn,
                call_kwargs,
                session,
                provider,
                is_async=self._is_async,
                is_stream=_is_sdk_stream,
                hide_chunk=hide_chunk,
            )
        if self._is_async:
            return base.call_async(real_fn, kwargs, session, provider)
        return base.call(real_fn, kwargs, session, provider)

    @base.SDKMethod
    def parse(self, **kwargs: Any) -> Any:
        """Intercept the raw-response parse closure with the sensor pipeline.

        The raw response is parsed eagerly so a billed-but-failed parse is
        reported here rather than silently at the caller's ``.parse()``;
        see :func:`_call_parse`.
        """
        return self._call(self._parse, kwargs, self._real.parse)

    def _parse(self, kwargs: dict[str, Any], target: tuple[Session, OpenAIProvider] | None) -> Any:
        if target is None:
            return self._real.parse(**kwargs)
        session, provider = target
        return _call_parse(
            self._real.parse, kwargs, session, provider, is_async=self._is_async, return_raw=True
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class SensorChat(base.SessionProxy):
    """Proxy for ``client.chat`` -- intercepts ``.completions``."""

    @property
    def completions(self) -> Any:
        """Return a :class:`SensorCompletions` proxy -- or the SDK's own
        ``completions`` resource for the request an outer interceptor
        (litellm) is making itself, since that interceptor already meters
        it (see ``base.outer_call_owns``; resolved by the code that makes
        the request). Typed ``Any`` for every caller: the two results
        share no named type, and callers use either as the SDK's
        ``completions`` resource."""
        if base.outer_call_owns("openai"):
            return self._real.completions
        return SensorCompletions(
            self._real.completions,
            self._session,
            self._provider,
            is_async=self._is_async,
            follow=self._follow,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class SensorResponses(base.SessionProxy):
    """Proxy for ``client.responses`` -- intercepts ``create()``, ``parse()``
    and ``with_raw_response``.

    OpenAI's Responses API (March 2025 and recommended for all new
    projects) lives at ``OpenAI.responses``, a direct sibling of
    ``OpenAI.chat``. ``create(stream=True)`` calls take the stream guard, and so
    does the ``responses.stream()`` helper, whose request goes through
    ``create``.

    Token usage extraction is handled by :class:`OpenAIProvider` which
    falls back to ``usage.input_tokens`` / ``usage.output_tokens``
    (the Responses API shape) when the chat shape is absent, and whose
    tool-invocation extraction covers the tool call items in
    ``response.output``; the shared post-call path in
    :mod:`flightdeck_sensor.interceptor.base` emits one ``tool_call``
    event per invocation.
    """

    @base.SDKMethod
    def create(self, **kwargs: Any) -> Any:
        """Intercept responses.create() -- sync or async dispatch.

        ``stream=True`` takes the stream guard: Responses streams carry
        their usage on the ``response.completed`` event, which the guard
        reads as the chunk passes through. No ``stream_options`` injection
        is needed on this API. A following async proxy resolves its
        session when the call is awaited (see
        :meth:`base.SessionProxy._call`).
        """
        return self._call(self._create, kwargs, self._real.create)

    def _create(self, kwargs: dict[str, Any], target: tuple[Session, OpenAIProvider] | None) -> Any:
        real_fn = self._real.create
        if target is None:
            return real_fn(**kwargs)
        session, provider = target
        if raw_views.body_unread(kwargs):
            return raw_views.send_deferred(
                real_fn,
                kwargs,
                session,
                provider,
                is_async=self._is_async,
                is_stream=_is_sdk_stream,
            )
        if kwargs.get("stream"):
            if self._is_async:

                async def _async_stream_create() -> base.GuardedAsyncStream:
                    guard = base.call_stream_async(real_fn, kwargs, session, provider)
                    # Opened eagerly so provider errors surface at create().
                    return await guard.open()

                return _async_stream_create()
            return base.call_stream(real_fn, kwargs, session, provider).open()
        if self._is_async:
            return base.call_async(real_fn, kwargs, session, provider)
        return base.call(real_fn, kwargs, session, provider)

    @base.SDKMethod
    def parse(self, **kwargs: Any) -> Any:
        """Intercept responses.parse() (structured outputs).

        Same pre/post intercept as a non-streaming ``create()``; the
        returned ``ParsedResponse`` carries the usual ``usage`` and the
        request id the SDK stamps on it. A response that fails the
        caller's ``text_format`` schema lands as a ``post_call`` followed
        by the ``llm_error``; see :func:`_call_parse`.
        """
        return self._call(self._parse, kwargs, self._real.parse)

    def _parse(self, kwargs: dict[str, Any], target: tuple[Session, OpenAIProvider] | None) -> Any:
        if target is None:
            return self._real.parse(**kwargs)
        session, provider = target
        return _view_aware_parse(self._real, kwargs, session, provider, is_async=self._is_async)

    @base.SDKMethod
    def stream(self, **kwargs: Any) -> Any:
        """Intercept responses.stream(): the SDK's own helper, whose
        request for a new response goes through :meth:`create` with
        ``stream=True`` and so takes the stream guard. Resuming a stored
        response (``stream(response_id=...)``) re-reads one that was
        already generated and passes through to the SDK's ``retrieve``.
        The request goes out on entry and finds its session then (see
        :meth:`base.SessionProxy._sends_later_to_follow`)."""
        if self._target() is None and not self._sends_later_to_follow():
            return self._real.stream(**kwargs)
        return _helper_stream(self, self._real, kwargs)

    @property
    def with_streaming_response(self) -> Any:
        """The SDK's streaming view built over this proxy (see
        :attr:`SensorCompletions.with_streaming_response`)."""
        return type(self._real.with_streaming_response)(self)

    @property
    def with_raw_response(self) -> _SensorRawResponseWrapper:
        """Return an intercept wrapper for ``responses.with_raw_response``.

        As on chat completions, the SDK's ``ResponsesWithRawResponse``
        captures the unwrapped ``create`` / ``parse`` bound methods at
        construction time, so letting ``__getattr__`` fall through to it
        would bypass the sensor for every raw-response call.
        """
        return _SensorRawResponseWrapper(
            self._real.with_raw_response,
            self._session,
            self._provider,
            is_async=self._is_async,
            follow=self._follow,
        )

    def __getattr__(self, name: str) -> Any:
        # Pass through: retrieve, delete, cancel, connect, compact,
        # input_items, input_tokens.
        return getattr(self._real, name)


class SensorEmbeddings(base.SessionProxy):
    """Proxy for ``client.embeddings`` -- intercepts ``create()``.

    Embeddings are common in RAG-heavy agent pipelines and counting
    their tokens is important for full agent-workflow accounting.
    The wrapper shape is identical to :class:`SensorResponses` -- only
    ``create()`` is intercepted, everything else passes through.

    Embeddings responses carry ``usage.prompt_tokens`` and
    ``usage.total_tokens`` only (no ``completion_tokens``); the
    existing chat path in :meth:`OpenAIProvider.extract_usage`
    already returns ``(prompt_tokens, 0)`` in that case, which is
    semantically correct -- embeddings produce vectors, not output
    text.
    """

    @base.SDKMethod
    def create(self, **kwargs: Any) -> Any:
        """Intercept embeddings.create() -- sync or async dispatch.

        Emits ``event_type="embeddings"`` (not the generic
        ``post_call``) so the dashboard can render embedding calls
        distinctly. Token accounting stays identical -- embeddings carry
        input tokens only, ``output_tokens=0`` as returned by
        :meth:`OpenAIProvider.extract_usage`.
        """
        # The request an outer interceptor (litellm) makes itself is
        # already metered by it: hand it to the SDK untouched (see
        # base.outer_call_owns).
        if base.outer_call_owns("openai"):
            return self._real.create(**kwargs)
        return self._call(self._create, kwargs, self._real.create)

    def _create(self, kwargs: dict[str, Any], target: tuple[Session, OpenAIProvider] | None) -> Any:
        real_fn = self._real.create
        if target is None:
            return real_fn(**kwargs)
        session, provider = target
        if raw_views.body_unread(kwargs):
            # The streaming view: metered when the caller parses it.
            return raw_views.send_deferred(
                real_fn,
                kwargs,
                session,
                provider,
                is_async=self._is_async,
                is_stream=_is_sdk_stream,
                event_type=EventType.EMBEDDINGS,
            )
        if self._is_async:
            return base.call_async(
                real_fn, kwargs, session, provider, event_type=EventType.EMBEDDINGS
            )
        return base.call(real_fn, kwargs, session, provider, event_type=EventType.EMBEDDINGS)

    @property
    def with_streaming_response(self) -> Any:
        """The SDK's streaming view built over this proxy (see
        :attr:`SensorCompletions.with_streaming_response`)."""
        return type(self._real.with_streaming_response)(self)

    @property
    def with_raw_response(self) -> Any:
        """The SDK's raw view built over this proxy; its ``create`` reaches
        this proxy with the view's header and is metered like a plain
        call."""
        return type(self._real.with_raw_response)(self)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class SensorLegacyCompletions(_CompletionsProxy):
    """Proxy for ``client.completions``, OpenAI's legacy completions
    endpoint -- intercepts ``create()``, its only method.

    The request carries a ``prompt`` in place of chat's ``messages``, which
    the provider's own adapter for it reads
    (:class:`OpenAILegacyCompletionsProvider`); everything else is as on
    chat: ``pre_call`` and ``post_call``, the policy check before the
    request, and the usage asked for on a stream.
    """

    def _target(self) -> tuple[Session, OpenAIProvider] | None:
        target = super()._target()
        if target is None:
            return None
        session, provider = target
        return session, provider.for_legacy_completions()

    def _asking(self, kwargs: dict[str, Any], provider: OpenAIProvider) -> tuple[Any, Any, Any]:
        """As on chat, but an ask of the sensor's own is taken back when
        the server refuses it (see :class:`_UsageAsk`)."""
        create, call_kwargs, hide_chunk = super()._asking(kwargs, provider)
        if hide_chunk is None or isinstance(_sent_stream_options(kwargs), Mapping):
            return create, call_kwargs, hide_chunk  # no stream, or the caller's own options
        ask = _UsageAsk(create, kwargs, provider.platform)
        return (ask.asend if self._is_async else ask.send), call_kwargs, ask.hide_chunk

    @base.SDKMethod
    def create(self, **kwargs: Any) -> Any:
        """Intercept completions.create() -- sync or async dispatch,
        streamed or not."""
        # The request an outer interceptor (litellm) makes itself is
        # already metered by it: hand it to the SDK untouched (see
        # base.outer_call_owns).
        if base.outer_call_owns("openai"):
            return self._real.create(**kwargs)
        return self._call(self._create, kwargs, self._real.create)

    @property
    def with_streaming_response(self) -> Any:
        """The SDK's streaming view built over this proxy (see
        :attr:`SensorCompletions.with_streaming_response`)."""
        return type(self._real.with_streaming_response)(self)

    @property
    def with_raw_response(self) -> Any:
        """The SDK's raw view built over this proxy (see
        :attr:`SensorEmbeddings.with_raw_response`)."""
        return type(self._real.with_raw_response)(self)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class SensorBeta(base.SessionProxy):
    """Proxy for ``client.beta`` on a ``wrap()``-built client --
    intercepts ``.chat`` (``beta.chat.completions.parse()`` /
    ``.stream()``); every other beta resource passes through."""

    @property
    def chat(self) -> Any:
        """A :class:`SensorChat` over the beta ``chat`` resource; the
        resource itself when the class patch already wrapped it, so a
        client that is both wrapped and patched is metered once."""
        real_chat = self._real.chat
        if isinstance(real_chat, SensorChat):
            return real_chat
        return SensorChat(
            real_chat, self._session, self._provider, is_async=self._is_async, follow=self._follow
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


# A sensor resource proxy class, for SensorOpenAI._resource.
_Proxy = TypeVar("_Proxy", bound=base.SessionProxy)


class SensorOpenAI(base.SessionProxy):
    """Proxy for ``openai.OpenAI`` or ``openai.AsyncOpenAI``.

    ``.chat``, ``.responses``, ``.embeddings`` and ``.completions`` are
    ``@property`` hooks -- this is how per-instance interception works.
    ``__getattr__`` delegates everything else to the wrapped client.

    With ``follow`` (what ``wrap()`` builds) each call reports to the
    session active when it is made, and with none goes to the SDK
    untouched (see :class:`base.FollowSession`).
    """

    def __init__(
        self,
        client: Any,
        session: Session,
        provider: OpenAIProvider | None = None,
        *,
        follow: bool = False,
    ) -> None:
        super().__init__(
            client,
            session,
            provider or _provider_for(client, session),
            is_async=_is_async_client(client),
            follow=base.FollowSession(client, _provider_for) if follow else None,
        )
        self._client = client

    def _resource(self, name: str, proxy_cls: type[_Proxy]) -> _Proxy:
        """The client's ``name`` resource behind a ``proxy_cls`` proxy."""
        return proxy_cls(
            getattr(self._client, name),
            self._session,
            self._provider,
            is_async=self._is_async,
            follow=self._follow,
        )

    @property
    def chat(self) -> SensorChat:
        """Return a :class:`SensorChat` proxy that intercepts completions."""
        return self._resource("chat", SensorChat)

    @property
    def responses(self) -> SensorResponses:
        """Return a :class:`SensorResponses` proxy that intercepts create()."""
        return self._resource("responses", SensorResponses)

    @property
    def embeddings(self) -> SensorEmbeddings:
        """Return a :class:`SensorEmbeddings` proxy that intercepts create()."""
        return self._resource("embeddings", SensorEmbeddings)

    @property
    def completions(self) -> SensorLegacyCompletions:
        """Return a :class:`SensorLegacyCompletions` proxy that intercepts
        create(). Over the SDK's own resource when the class patch wrapped
        it too, so the call is metered once, and is this client's to police
        while the class is unpatched, as its other resources are."""
        real = self._client.completions
        if isinstance(real, SensorLegacyCompletions):
            real = real._real
        return SensorLegacyCompletions(
            real, self._session, self._provider, is_async=self._is_async, follow=self._follow
        )

    @property
    def beta(self) -> SensorBeta:
        """Return a :class:`SensorBeta` proxy that intercepts ``beta.chat``."""
        return self._resource("beta", SensorBeta)

    def with_options(self, **kwargs: Any) -> SensorOpenAI:
        """Return a new SensorOpenAI wrapping a client with updated options."""
        new_client = self._client.with_options(**kwargs)
        return SensorOpenAI(
            new_client, self._session, self._provider, follow=self._follow is not None
        )

    @property
    def with_raw_response(self) -> Any:
        """The SDK's raw client view built over this proxy, so
        ``client.with_raw_response.chat.completions.create`` reaches the
        sensor's resource proxies with the view's header, as on a
        class-patched client."""
        return type(self._client.with_raw_response)(self)

    @property
    def with_streaming_response(self) -> Any:
        """The SDK's streaming client view built over this proxy (see
        :attr:`with_raw_response`)."""
        return type(self._client.with_streaming_response)(self)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _inject_stream_options(kwargs: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Inject ``stream_options={"include_usage": True}`` into a copy of kwargs.

    OpenAI does not return token usage in streaming responses by default.
    This option makes the final chunk carry a ``usage`` field. Returns the
    kwargs to send and whether the caller had asked for usage themselves,
    in which case that chunk is theirs; otherwise the guard absorbs it.
    """
    result = copy.copy(kwargs)
    existing = result.get("stream_options")
    caller_asked = isinstance(existing, dict) and bool(existing.get("include_usage"))
    if isinstance(existing, dict):
        existing = {**existing, "include_usage": True}
        result["stream_options"] = existing
    else:
        result["stream_options"] = {"include_usage": True}
    return result, caller_asked


def _is_usage_only_chunk(chunk: Any) -> bool:
    """The chunk OpenAI appends when usage was requested: it carries
    ``usage`` and an empty ``choices`` list, which the usual loop body
    (``chunk.choices[0]``) does not expect."""
    return getattr(chunk, "usage", None) is not None and not getattr(chunk, "choices", None)


def _forget_null_usage(chunk: Any) -> None:
    """Once usage is asked for, OpenAI sets ``"usage": null`` on every
    chunk before the last: take ``usage`` out of the chunk's set fields,
    so the chunk is built with the fields it has when usage is not asked
    for (``to_dict()``, ``model_dump(exclude_unset=True)`` and
    ``model_fields_set`` match). Best effort; a chunk whose usage is not
    null is left alone."""
    if getattr(chunk, "usage", True) is not None:
        return
    with contextlib.suppress(Exception):
        fields = getattr(chunk, "__pydantic_fields_set__", None)  # pydantic 2
        if not isinstance(fields, set):
            fields = vars(chunk).get("__fields_set__")  # pydantic 1
        if isinstance(fields, set):
            fields.discard("usage")


def _hide_asked_usage(chunk: Any) -> bool:
    """The guard's ``hide_chunk`` for a stream whose usage the sensor asked
    for: the usage chunk is absorbed (the guard still meters it and feeds
    it to the accumulator), and every chunk handed on loses the
    ``"usage": null`` the ask added (see :func:`_forget_null_usage`)."""
    if _is_usage_only_chunk(chunk):
        return True
    _forget_null_usage(chunk)
    return False


# ----------------------------------------------------------------------
# litellm's own requests: usage asked for, and undone, at the SDK
# ----------------------------------------------------------------------
#
# A litellm call that litellm sends through the OpenAI SDK reaches the
# SDK's completion resources under the litellm call's mark. The request
# litellm built is final there, so that is where the sensor asks for
# usage: ``include_usage`` is set when the body the SDK will send (its
# arguments with ``extra_body`` merged over them, as the SDK merges it)
# does not ask for it, an explicit ``include_usage: false`` included, and
# what the ask causes -- the usage chunk and the ``"usage": null`` on the
# other chunks -- is taken out of the SDK stream before litellm reads it.
# The counts, whoever asked, are handed to the litellm call on its mark
# (``base.OuterCall.usage``), which its guard reports as the call's only
# counts; nothing here emits an event. Only the request litellm's
# provider request code makes (``_litellm_requests.LITELLM_SDK_REQUESTS``)
# is touched: any other SDK call made under the mark (a litellm callback,
# guardrail or health check) is an ordinary call, which the proxies
# police and report and the hook leaves as it is.
#
# litellm sends a request in one of two ways: through a resource's
# ``create``, or (its OpenAI chat requests on 1.113) by calling the
# client's ``post`` itself with the finished body. Both are hooked. A
# ``create`` posts through the same method, and that request is taken at
# ``create`` only (see ``_litellm_requests.posted_by_litellm``).

# The SDK's completion resources whose ``create`` the hook wraps:
# (module, class) for chat completions and legacy completions.
_LITELLM_HOOKED = (
    ("openai.resources.chat", "Completions"),
    ("openai.resources.chat", "AsyncCompletions"),
    ("openai.resources", "Completions"),
    ("openai.resources", "AsyncCompletions"),
)
# The SDK's base clients, whose ``post`` the hook wraps.
_LITELLM_HOOKED_CLIENTS = (
    ("openai._base_client", "SyncAPIClient"),
    ("openai._base_client", "AsyncAPIClient"),
)
# The attribute on a hooked class holding its own ``create`` or ``post``.
_LITELLM_HOOK_SENTINEL = "_flightdeck_litellm_hook_create"
# Marks the hook's wrapper.
_LITELLM_HOOK_MARK = "_flightdeck_litellm_hook"
# The resource method and the client method the hook wraps.
_CREATE = "create"
_POST = "post"
# The path litellm posts a chat request to itself.
_CHAT_COMPLETIONS_PATH = "/chat/completions"


def _undo_possible() -> bool:
    """Whether the SDK's streams read their events through ``_iterator``
    (every openai release from 1.0), the one place the hook can take out
    what its addition causes. Without it, the hook asks for nothing."""
    try:
        from openai import AsyncStream, Stream

        return all("_iterator" in cls.__init__.__code__.co_names for cls in (Stream, AsyncStream))
    except Exception:
        return False


def _requested_by_litellm() -> bool:
    """Whether the SDK call in progress is a provider request litellm
    sends (see :func:`_litellm_requests.requested_by_litellm`). A request
    from anywhere else is left alone, so a litellm release that moves the
    request reads as no ask (the estimate), never as a changed request of
    some other caller."""
    return _litellm_requests.requested_by_litellm(sys._getframe(1))


def _sent_stream_options(kwargs: dict[str, Any]) -> Any:
    """The ``stream_options`` of the body the SDK sends: ``extra_body`` is
    merged over the arguments key by key, so its ``stream_options``, when
    it has one, replaces the argument whole."""
    extra = kwargs.get("extra_body")
    if isinstance(extra, Mapping) and "stream_options" in extra:
        return extra["stream_options"]
    return kwargs.get("stream_options")


def _usage_asked(kwargs: dict[str, Any]) -> bool:
    """Whether the body the SDK sends asks the provider for usage."""
    options = _sent_stream_options(kwargs)
    return isinstance(options, Mapping) and bool(options.get("include_usage"))


_USAGE_READER: OpenAIProvider | None = None


def _hand_over(mark: base.OuterCall, chunk: Any) -> None:
    """Leave the usage a chunk carries on the litellm call's mark: its
    counts, and the usage object as the provider returned it."""
    global _USAGE_READER
    if getattr(chunk, "usage", None) is None:
        return
    _keep_returned_usage(mark, chunk)
    with contextlib.suppress(Exception):
        if _USAGE_READER is None:
            _USAGE_READER = OpenAIProvider()
        found = _USAGE_READER.usage_from_stream_chunk(chunk)
        if found is not None:
            mark.usage = found if mark.usage is None else base._merge_usage(mark.usage, found)


def _keep_returned_usage(mark: base.OuterCall, chunk: Any) -> None:
    """Keep the usage object a chunk carries, with the fields the provider
    returned, for the litellm call's stored response (the counts are
    cumulative, so the last one is the call's)."""
    with contextlib.suppress(Exception):
        dumped = chunk.usage.model_dump(mode="json", exclude_unset=True)
        if isinstance(dumped, dict):
            mark.returned_usage = dumped


def _undone(iterator: Any, added: bool, mark: base.OuterCall) -> Iterator[Any]:
    """The SDK stream's events as litellm reads them: the usage is handed
    over, and when the hook asked for it, the usage chunk is taken out and
    the other chunks lose the ``"usage": null`` the ask added."""
    for chunk in iterator:
        _hand_over(mark, chunk)
        if added:
            if _is_usage_only_chunk(chunk):
                continue
            _forget_null_usage(chunk)
        yield chunk


async def _aundone(iterator: Any, added: bool, mark: base.OuterCall) -> AsyncIterator[Any]:
    """Async form of :func:`_undone`."""
    async for chunk in iterator:
        _hand_over(mark, chunk)
        if added:
            if _is_usage_only_chunk(chunk):
                continue
            _forget_null_usage(chunk)
        yield chunk


def _hook_the_stream(result: Any, added: bool, mark: base.OuterCall) -> None:
    """Read the SDK stream ``result`` is (or, for a raw response, parses
    to: the SDK caches the parsed stream, which litellm's own ``parse()``
    then gets) through :func:`_undone`. The stream object stays the SDK's,
    with its own protocol."""
    from openai import AsyncStream, Stream

    stream = result
    if not isinstance(stream, (Stream, AsyncStream)):
        parse = getattr(result, "parse", None)
        if not callable(parse):
            return
        stream = parse()
    if isinstance(stream, AsyncStream):
        stream._iterator = _aundone(stream._iterator, added, mark)
    elif isinstance(stream, Stream):
        stream._iterator = _undone(stream._iterator, added, mark)


def _can_ask(kwargs: dict[str, Any]) -> bool:
    """Whether the hook can set the ask in the body: an ``extra_body`` the
    SDK merges (a mapping, or none) and an SDK stream it can take the
    ask's results out of."""
    extra = kwargs.get("extra_body")
    return (extra is None or isinstance(extra, Mapping)) and _undo_possible()


def _with_usage_asked(kwargs: dict[str, Any]) -> dict[str, Any]:
    """``kwargs`` with ``include_usage: true`` where it lands in the body
    the SDK sends: in the ``stream_options`` of ``extra_body`` when that
    has one (it replaces the argument), else in the argument. Its other
    keys are kept."""
    options = _sent_stream_options(kwargs)
    asked = {**(options if isinstance(options, Mapping) else {}), "include_usage": True}
    extra = kwargs.get("extra_body")
    if isinstance(extra, Mapping) and "stream_options" in extra:
        return {**kwargs, "extra_body": {**extra, "stream_options": asked}}
    return {**kwargs, "stream_options": asked}


def _take_request(mark: base.OuterCall, kwargs: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Take a streamed request as the litellm call's: its counts are the
    only ones the call reports (an earlier attempt's never carry over).
    Returns the arguments to send and whether the hook added the ask."""
    mark.sent_through_sdk = True
    mark.usage = None
    mark.returned_usage = None
    added = not _usage_asked(kwargs) and _can_ask(kwargs)
    return (_with_usage_asked(kwargs) if added else kwargs), added


async def _hooked_result(pending: Any, added: bool, mark: base.OuterCall) -> Any:
    """The response an async hooked method awaits, its stream hooked."""
    result = await pending
    _hook_the_stream(result, added, mark)
    return result


def _litellm_hooked(create: Any, *, is_async: bool) -> Any:
    """``create`` of an SDK completion resource with the litellm request
    hook: a streamed request litellm's own code makes while a litellm call
    is in flight asks for usage when its body does not, and its stream is
    read through :func:`_undone`; every other call is ``create`` as is."""

    def _prepared(kwargs: dict[str, Any]) -> tuple[base.OuterCall, dict[str, Any], bool] | None:
        mark = base.current_outer_call()
        if mark is None or not kwargs.get("stream") or not _requested_by_litellm():
            return None
        sent, added = _take_request(mark, kwargs)
        return mark, sent, added

    if is_async:
        # The SDK's async ``create`` is a plain function returning a
        # coroutine (its argument errors raise at the call), and so is this.
        @functools.wraps(create)
        def _acreate(self: Any, *args: Any, **kwargs: Any) -> Any:
            prepared = _prepared(kwargs)
            if prepared is None:
                return create(self, *args, **kwargs)
            mark, sent, added = prepared
            return _hooked_result(create(self, *args, **sent), added, mark)

        setattr(_acreate, _LITELLM_HOOK_MARK, True)
        return _acreate

    @functools.wraps(create)
    def _create(self: Any, *args: Any, **kwargs: Any) -> Any:
        prepared = _prepared(kwargs)
        if prepared is None:
            return create(self, *args, **kwargs)
        mark, sent, added = prepared
        result = create(self, *args, **sent)
        _hook_the_stream(result, added, mark)
        return result

    setattr(_create, _LITELLM_HOOK_MARK, True)
    return _create


def _post_as_create(kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """A ``post`` call's arguments as the ``create`` arguments the request
    is made of: the body's keys, and as ``extra_body`` the options'
    ``extra_json``, which the SDK merges over the body. None when they are
    not the mappings the hook can read."""
    body, options = kwargs.get("body"), kwargs.get("options") or {}
    if not isinstance(body, Mapping) or not isinstance(options, Mapping):
        return None
    return {**body, "extra_body": options.get("extra_json")}


def _post_with_usage_asked(kwargs: dict[str, Any], asked: dict[str, Any]) -> dict[str, Any]:
    """The ``post`` arguments ``kwargs`` with the ask that ``asked``, the
    ``create`` arguments :func:`_with_usage_asked` returned for them, holds."""
    extra = asked["extra_body"]
    if isinstance(extra, Mapping) and "stream_options" in extra:
        return {**kwargs, "options": {**kwargs["options"], "extra_json": extra}}
    return {**kwargs, "body": {**kwargs["body"], "stream_options": asked["stream_options"]}}


def _litellm_hooked_post(post: Any, *, is_async: bool) -> Any:
    """``post`` of an SDK base client with the litellm request hook, for the
    streamed chat request litellm posts itself: as :func:`_litellm_hooked`.
    Every other request, those the SDK's own resources post included, is
    ``post`` as is."""

    def _prepared(
        args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[base.OuterCall, dict[str, Any], bool] | None:
        mark = base.current_outer_call()
        if (
            mark is None
            or not kwargs.get("stream")
            or (args[0] if args else kwargs.get("path")) != _CHAT_COMPLETIONS_PATH
            or not _litellm_requests.posted_by_litellm(sys._getframe(1))
        ):
            return None
        request = _post_as_create(kwargs)
        if request is None:
            return None
        sent, added = _take_request(mark, request)
        return mark, (_post_with_usage_asked(kwargs, sent) if added else kwargs), added

    if is_async:
        # The SDK's async ``post`` is a coroutine function, which callers
        # can test for (a retry decorator does), and so is this. The check
        # then runs when the call is awaited: litellm's request function,
        # or the SDK's own ``create``, is the frame awaiting it.
        @functools.wraps(post)
        async def _apost(self: Any, *args: Any, **kwargs: Any) -> Any:
            prepared = _prepared(args, kwargs)
            if prepared is None:
                return await post(self, *args, **kwargs)
            mark, sent, added = prepared
            return await _hooked_result(post(self, *args, **sent), added, mark)

        setattr(_apost, _LITELLM_HOOK_MARK, True)
        return _apost

    @functools.wraps(post)
    def _post(self: Any, *args: Any, **kwargs: Any) -> Any:
        prepared = _prepared(args, kwargs)
        if prepared is None:
            return post(self, *args, **kwargs)
        mark, sent, added = prepared
        result = post(self, *args, **sent)
        _hook_the_stream(result, added, mark)
        return result

    setattr(_post, _LITELLM_HOOK_MARK, True)
    return _post


def _hooked_methods() -> list[tuple[type, str, Any]]:
    """The (class, method name, hook) triples the installed SDK has."""
    import importlib

    found: list[tuple[type, str, Any]] = []
    for classes, method, hook in (
        (_LITELLM_HOOKED, _CREATE, _litellm_hooked),
        (_LITELLM_HOOKED_CLIENTS, _POST, _litellm_hooked_post),
    ):
        for module_name, class_name in classes:
            with contextlib.suppress(Exception):
                cls = getattr(importlib.import_module(module_name), class_name)
                found.append((cls, method, hook))
    return found


def _install_litellm_hook() -> None:
    """Wrap ``create`` on the SDK's completion resources and ``post`` on
    its base clients (idempotent)."""
    for cls, method, hook in _hooked_methods():
        original = cls.__dict__.get(method)
        if original is None or getattr(original, _LITELLM_HOOK_MARK, False):
            continue
        setattr(cls, _LITELLM_HOOK_SENTINEL, original)
        setattr(cls, method, hook(original, is_async=cls.__name__.startswith("Async")))


def _remove_litellm_hook() -> None:
    """Give each hooked class its own method back."""
    for cls, method, _hook in _hooked_methods():
        original = cls.__dict__.get(_LITELLM_HOOK_SENTINEL)
        if original is not None:
            setattr(cls, method, original)
            delattr(cls, _LITELLM_HOOK_SENTINEL)


# ----------------------------------------------------------------------
# Class-level patching: descriptor and patch/unpatch functions
# ----------------------------------------------------------------------


def _current_session() -> Session | None:
    """Lazy lookup of the active flightdeck_sensor session.

    See the matching helper in ``interceptor/anthropic.py`` for the
    circular-import rationale.
    """
    import flightdeck_sensor

    return flightdeck_sensor._session


def _follow_for(client: Any, patched_on: tuple[type, str] | None) -> base.FollowSession:
    """How a proxy the class patch hands out for ``client`` finds its
    session: the one active at each call, while the class in
    ``patched_on`` still carries the sentinel attribute named there. The
    proxy outlives the session it was first built in -- in the client's
    ``__dict__``, or in a framework that keeps ``client.chat.completions``
    -- so after ``teardown()`` its calls go to the SDK untouched, and
    after a new ``init()`` and ``patch()`` they report to the new
    session."""
    return base.FollowSession(client, _provider_for, patched_on)


def _following_proxy(
    proxy_cls: type[_Proxy],
    raw: Any,
    client: Any,
    *,
    is_async: bool,
    patched_on: tuple[type, str] | None,
) -> _Proxy:
    """The sensor proxy the class patch hands out over ``raw``, a resource
    of ``client``. With no session active (inside ``teardown()``, once the
    session has ended and before the patch comes off) it is the same
    proxy, built with none: the client or a framework may keep it, and
    what is made from it, into the next session, which then polices and
    reports its requests like any other."""
    session = _current_session()
    return proxy_cls(
        raw,
        session,
        None if session is None else _provider_for(client, session),
        is_async=is_async,
        follow=_follow_for(client, patched_on),
    )


class _OpenAIResourceDescriptor:
    """Replacement for a resource's ``cached_property`` on OpenAI clients;
    each subclass names the proxy it hands out.

    The Anthropic interceptor patches the resource classes instead (see
    ``interceptor/anthropic.py``). On first access on a given instance,
    obtains the raw resource by invoking the original
    ``cached_property``'s underlying function, wraps it in the sensor's
    proxy, and stores the wrapped version in ``instance.__dict__[name]``
    so subsequent accesses bypass the descriptor. The proxy reports each
    call to the session active at that call and passes it through when
    there is none or the class is unpatched (see :func:`_follow_for`), so
    the client keeps working across ``teardown()`` and a new ``init()``,
    whether or not a session was active at the first access (see
    :func:`_following_proxy`).
    """

    _proxy_cls: type[base.SessionProxy]

    def __init__(
        self,
        original: Any,
        is_async: bool,
    ) -> None:
        self._original = original  # the original functools.cached_property
        self._is_async = is_async
        self._attr_name: str | None = None
        # The class this descriptor is installed on and its sentinel
        # attribute; set by _patch_one_resource.
        self._patched_on: tuple[type, str] | None = None

    def __set_name__(self, owner: type, name: str) -> None:
        self._attr_name = name

    def _client_of(self, instance: Any) -> Any:
        """The client whose endpoint the provider is attributed to."""
        return instance

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return self

        wrapped = _following_proxy(
            self._proxy_cls,
            self._original.func(instance),
            self._client_of(instance),
            is_async=self._is_async,
            patched_on=self._patched_on,
        )

        if self._attr_name is not None:
            instance.__dict__[self._attr_name] = wrapped

        return wrapped


class _OpenAIChatDescriptor(_OpenAIResourceDescriptor):
    """``chat``: a :class:`SensorChat` over ``Chat`` / ``AsyncChat``."""

    _proxy_cls = SensorChat


class _OpenAIBetaChatDescriptor(_OpenAIChatDescriptor):
    """Replacement for the ``chat`` cached_property on the SDK's ``Beta``
    / ``AsyncBeta`` resource (``client.beta.chat``), so
    ``client.beta.chat.completions.parse()`` and ``.stream()`` are
    intercepted as ``client.chat.completions`` is. The instance is the
    beta resource; the provider is attributed to the client it holds."""

    def _client_of(self, instance: Any) -> Any:
        return getattr(instance, "_client", instance)


class _OpenAIResponsesDescriptor(_OpenAIResourceDescriptor):
    """``responses``: a :class:`SensorResponses` over ``Responses`` /
    ``AsyncResponses``."""

    _proxy_cls = SensorResponses


class _OpenAIEmbeddingsDescriptor(_OpenAIResourceDescriptor):
    """``embeddings``: a :class:`SensorEmbeddings` over ``Embeddings`` /
    ``AsyncEmbeddings``."""

    _proxy_cls = SensorEmbeddings


class _OpenAILegacyCompletionsDescriptor(_OpenAIResourceDescriptor):
    """``completions``, the legacy endpoint: a
    :class:`SensorLegacyCompletions` over ``Completions`` /
    ``AsyncCompletions``."""

    _proxy_cls = SensorLegacyCompletions


# The instance attribute holding the proxies an
# :class:`_OpenAIConstructedResourceDescriptor` has handed out, keyed by
# resource name.
_CONSTRUCTED_PROXIES_ATTR = "_flightdeck_resource_proxies"


class _OpenAIConstructedResourceDescriptor:
    """The sensor's hook for a resource the client builds in its
    constructor (``self.chat = resources.Chat(self)``), the layout of
    openai before 1.78; from 1.78 the resources are ``cached_property``
    descriptors, which the :class:`_OpenAIResourceDescriptor` classes
    replace.

    An instance attribute shadows a plain descriptor, so this is a data
    descriptor (it defines ``__set__``), which Python consults before the
    instance ``__dict__``. ``__set__`` stores the SDK's resource in the
    instance ``__dict__`` as the constructor intended; ``__get__`` reads it
    from there and hands out the sensor proxy (``wrapper_cls``) over it
    (see :func:`_following_proxy`). The proxy is kept per instance and
    reused while the resource and the session are the ones it was built
    for, so ``client.chat is client.chat`` holds. A proxy handed out
    earlier and kept elsewhere (the client-level raw view the constructor
    builds) reports each call to the session active at that call. Because the resource
    always lives in the instance ``__dict__``, a client built before
    :func:`patch_openai_classes` is metered from its next access, and
    :func:`unpatch_openai_classes` (which deletes this descriptor) leaves
    every client with its own resource again.
    """

    def __init__(
        self,
        wrapper_cls: type,
        *,
        is_async: bool,
        attr_name: str,
        patched_on: tuple[type, str] | None = None,
    ) -> None:
        self._wrapper_cls = wrapper_cls
        self._is_async = is_async
        # Set here as well as by ``__set_name__``, which Python does not
        # call for a descriptor assigned to a class after it is created.
        self._attr_name = attr_name
        self._patched_on = patched_on

    def __set_name__(self, owner: type, name: str) -> None:
        self._attr_name = name

    def __set__(self, instance: Any, value: Any) -> None:
        instance.__dict__[self._attr_name] = value

    def __delete__(self, instance: Any) -> None:
        try:
            del instance.__dict__[self._attr_name]
        except KeyError:
            raise AttributeError(self._attr_name) from None

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return self
        try:
            raw = instance.__dict__[self._attr_name]
        except KeyError:
            raise AttributeError(self._attr_name) from None

        proxies = instance.__dict__.setdefault(_CONSTRUCTED_PROXIES_ATTR, {})
        kept = proxies.get(self._attr_name)
        if kept is not None and kept._real is raw and kept._session is _current_session():
            return kept
        wrapped: Any = _following_proxy(
            self._wrapper_cls,
            raw,
            instance,
            is_async=self._is_async,
            patched_on=self._patched_on,
        )
        proxies[self._attr_name] = wrapped
        return wrapped


def _built_in_constructor(cls: Any, attr_name: str) -> bool:
    """Whether ``cls`` declares ``attr_name`` as an instance attribute its
    constructor assigns (openai before 1.78 annotates each resource on the
    client class and builds it in ``__init__``) rather than as a
    class-level descriptor."""
    try:
        annotations = inspect.get_annotations(cls)
    except (TypeError, ValueError):
        return False
    return attr_name in annotations


# ----------------------------------------------------------------------
# Resource patch table
# ----------------------------------------------------------------------
#
# Each entry describes one resource on the OpenAI / AsyncOpenAI classes
# that the class-level patch installs a descriptor for. The same table
# drives both :func:`patch_openai_classes` and
# :func:`unpatch_openai_classes` so the set of patched resources is
# defined in exactly one place.
#
# ``sentinel_attr`` is the attribute used for idempotency. The chat
# entry keeps the historical name ``_flightdeck_patched`` because
# ``flightdeck_sensor.wrap()`` (and existing unit tests) check for it
# to decide whether a client is already covered by the class-level
# patch. The other entries use per-resource sentinels so multiple
# resources can coexist on the same class.
#
# The last element is the sensor proxy for the resource, which
# :class:`_OpenAIConstructedResourceDescriptor` hands out on an SDK whose
# client builds the resource in its constructor.

_OPENAI_PATCH_RESOURCES: tuple[tuple[str, str, type, type], ...] = (
    ("chat", "_flightdeck_patched", _OpenAIChatDescriptor, SensorChat),
    ("responses", "_flightdeck_patched_responses", _OpenAIResponsesDescriptor, SensorResponses),
    (
        "embeddings",
        "_flightdeck_patched_embeddings",
        _OpenAIEmbeddingsDescriptor,
        SensorEmbeddings,
    ),
    (
        "completions",
        "_flightdeck_patched_completions",
        _OpenAILegacyCompletionsDescriptor,
        SensorLegacyCompletions,
    ),
)

# The sentinel value of a resource patched with
# :class:`_OpenAIConstructedResourceDescriptor`: there is no class-level
# original to restore, so unpatching deletes the descriptor instead.
_CONSTRUCTED_RESOURCE = "constructed-resource"

# The ``chat`` resource on ``Beta`` / ``AsyncBeta`` (``client.beta.chat``)
# and the sentinel holding its original cached_property. Patched on the
# beta resource classes rather than the client classes, so it sits
# outside the client table above.
BETA_CHAT_ATTR = "chat"
_BETA_CHAT_SENTINEL = "_flightdeck_patched_beta_chat"


def patch_openai_classes(quiet: bool = False) -> None:
    """Class-level patch for ``openai.OpenAI`` and ``AsyncOpenAI``.

    Idempotent: a second call is a no-op. Mirrors the Anthropic
    counterpart in ``interceptor/anthropic.py``.

    For each (class, resource) pair:

    1. Check ``hasattr(cls, sentinel_attr)`` -- if present, skip.
    2. Capture the original ``cached_property`` from ``cls.__dict__``.
    3. Store the captured original on the per-resource sentinel so
       :func:`unpatch_openai_classes` can restore it.
    4. Replace ``cls.<resource>`` with a fresh descriptor instance.

    The resources patched are ``chat``, ``responses``, ``embeddings`` and
    the legacy ``completions``. See :data:`_OPENAI_PATCH_RESOURCES`. On openai
    before 1.78, whose clients build each resource in the constructor, step 2
    finds no descriptor and a
    :class:`_OpenAIConstructedResourceDescriptor` is installed instead,
    for each resource the client class declares. The ``chat``
    resource of ``client.beta`` is patched on the SDK's ``Beta`` /
    ``AsyncBeta`` classes the same way, where the SDK has it.

    If ``openai`` is not installed, or is older than
    :data:`_MIN_SDK_VERSION`, this is a no-op.
    """
    if not _OPENAI_AVAILABLE:
        if not quiet:
            _log.debug("openai not installed or unsupported; skipping patch")
        return

    _install_litellm_hook()
    for attr_name, sentinel_attr, descriptor_cls, wrapper_cls in _OPENAI_PATCH_RESOURCES:
        _patch_one_resource(
            _OrigOpenAI,
            attr_name=attr_name,
            sentinel_attr=sentinel_attr,
            descriptor_cls=descriptor_cls,
            is_async=False,
            quiet=quiet,
            wrapper_cls=wrapper_cls,
        )
        _patch_one_resource(
            _OrigAsyncOpenAI,
            attr_name=attr_name,
            sentinel_attr=sentinel_attr,
            descriptor_cls=descriptor_cls,
            is_async=True,
            quiet=quiet,
            wrapper_cls=wrapper_cls,
        )
    for beta_cls, is_async in ((_OrigBeta, False), (_OrigAsyncBeta, True)):
        # Only where the installed SDK's beta resource has a ``chat``.
        if beta_cls is not None and BETA_CHAT_ATTR in beta_cls.__dict__:
            _patch_one_resource(
                beta_cls,
                attr_name=BETA_CHAT_ATTR,
                sentinel_attr=_BETA_CHAT_SENTINEL,
                descriptor_cls=_OpenAIBetaChatDescriptor,
                is_async=is_async,
                quiet=quiet,
            )


def _patch_one_resource(
    cls: Any,
    *,
    attr_name: str,
    sentinel_attr: str,
    descriptor_cls: type,
    is_async: bool,
    quiet: bool,
    wrapper_cls: type | None = None,
) -> None:
    """Patch one resource attribute on one OpenAI / AsyncOpenAI class.

    Parameterized form of the previous ``_patch_one_class`` so that
    ``chat``, ``responses``, ``embeddings`` and ``completions`` all share
    the same helper instead of copy-pasted variants. Each resource has
    its own idempotency sentinel attribute so multiple patched
    resources coexist on the same class.

    A class with no descriptor for the resource that declares it as an
    instance attribute its constructor builds (openai before 1.78) gets a
    :class:`_OpenAIConstructedResourceDescriptor` handing out
    ``wrapper_cls``. A class that has neither (a resource the installed
    SDK predates, such as ``responses`` before 1.66) is left alone.
    """
    if hasattr(cls, sentinel_attr):
        return  # already patched, idempotent no-op

    orig_descriptor = cls.__dict__.get(attr_name)
    if orig_descriptor is None and wrapper_cls is not None:
        if _built_in_constructor(cls, attr_name):
            constructed = _OpenAIConstructedResourceDescriptor(
                wrapper_cls,
                is_async=is_async,
                attr_name=attr_name,
                patched_on=(cls, sentinel_attr),
            )
            setattr(cls, sentinel_attr, _CONSTRUCTED_RESOURCE)
            setattr(cls, attr_name, constructed)
            if not quiet:
                _log.info("Patched %s.%s (built in the constructor)", cls.__name__, attr_name)
        else:
            _log.debug("patch: %s has no %r resource; skipping", cls.__name__, attr_name)
        return
    if orig_descriptor is None:
        if not quiet:
            _log.warning(
                "patch: %s has no %r descriptor; skipping",
                cls.__name__,
                attr_name,
            )
        return

    setattr(cls, sentinel_attr, orig_descriptor)
    new_descriptor = descriptor_cls(
        orig_descriptor,
        is_async=is_async,
    )
    new_descriptor._attr_name = attr_name
    new_descriptor._patched_on = (cls, sentinel_attr)
    setattr(cls, attr_name, new_descriptor)

    if not quiet:
        _log.info("Patched %s.%s descriptor", cls.__name__, attr_name)


def unpatch_openai_classes() -> None:
    """Reverse :func:`patch_openai_classes`. Idempotent.

    Restores the original ``cached_property`` for each patched
    resource and removes the per-resource sentinel attributes.

    Instances that have already accessed a patched resource keep the
    sensor's proxy in their ``__dict__``; it passes every call straight
    to the SDK while the class is unpatched, and reports again once the
    class is patched again with a session active.
    """
    if not _OPENAI_AVAILABLE:
        return
    _remove_litellm_hook()
    for attr_name, sentinel_attr, _descriptor_cls, _wrapper_cls in _OPENAI_PATCH_RESOURCES:
        _unpatch_one_resource(
            _OrigOpenAI,
            attr_name=attr_name,
            sentinel_attr=sentinel_attr,
        )
        _unpatch_one_resource(
            _OrigAsyncOpenAI,
            attr_name=attr_name,
            sentinel_attr=sentinel_attr,
        )
    for beta_cls in (_OrigBeta, _OrigAsyncBeta):
        if beta_cls is not None:
            _unpatch_one_resource(
                beta_cls, attr_name=BETA_CHAT_ATTR, sentinel_attr=_BETA_CHAT_SENTINEL
            )


def _unpatch_one_resource(
    cls: Any,
    *,
    attr_name: str,
    sentinel_attr: str,
) -> None:
    """Unpatch one resource on one OpenAI / AsyncOpenAI class. A resource
    the client builds in its constructor had no class-level original, so
    its descriptor is deleted and every instance reads its own resource
    again."""
    orig_descriptor = getattr(cls, sentinel_attr, None)
    if orig_descriptor is None:
        return  # not patched, idempotent no-op
    if orig_descriptor is _CONSTRUCTED_RESOURCE:
        delattr(cls, attr_name)
    else:
        setattr(cls, attr_name, orig_descriptor)
    delattr(cls, sentinel_attr)
