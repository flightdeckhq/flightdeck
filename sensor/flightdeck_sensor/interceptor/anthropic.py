"""Anthropic interceptor: resource-level patch of the ``Messages`` classes.

Two intercept paths exist for Anthropic clients:

1. **Resource-level patching (recommended)** -- :func:`patch_anthropic_classes`
   replaces ``create``, ``stream`` and ``parse`` on the four resource
   classes every Anthropic client hands out --
   ``anthropic.resources.messages.messages.Messages`` / ``AsyncMessages``
   and their beta twins under ``anthropic.resources.beta.messages`` --
   with methods that route the call through the shared guard core in
   :mod:`flightdeck_sensor.interceptor.base`. The patch lives on the
   resource, not the client, so it covers every client class the SDK
   ships: ``Anthropic`` / ``AsyncAnthropic`` build the resource through a
   class-level ``cached_property``, while ``AnthropicBedrock``,
   ``AnthropicVertex``, ``AnthropicBedrockMantle`` and their async forms
   assign ``self.messages = Messages(self)`` as a plain instance
   attribute in ``__init__``, and ``AnthropicFoundry`` returns a
   ``Messages`` subclass -- none of which a descriptor installed on the
   ``Anthropic`` class would ever see. Frameworks that build their own
   clients (``langchain-anthropic``, ``llama-index-llms-anthropic``,
   CrewAI) are covered the same way.

   The SDK's ``with_raw_response`` and ``with_streaming_response`` views
   wrap the resource's own ``create`` / ``parse`` at construction time
   (``MessagesWithRawResponse.__init__`` does
   ``self.create = to_raw_response_wrapper(messages.create)``), so once
   the resource method is patched a view first touched afterwards is
   intercepted too; a view first touched before ``patch()`` keeps the
   unpatched method it bound and is not metered. The
   raw view returns a response whose body is already read and whose
   ``parse()`` is synchronous on both client kinds, so it is metered
   like a plain call. The streaming view hands the caller an unread
   response, so the sensor returns a proxy that defers metering to the
   caller's ``parse()`` (``await parse()`` on the async client) and
   never reads the body itself.

2. **Per-instance wrapping** -- :class:`SensorAnthropic` wraps a
   single client instance via the public ``flightdeck_sensor.wrap()``
   API. Any SDK client (``anthropic._base_client.BaseClient``
   subclass) is accepted. Useful for code that wants to opt into
   observability for one specific client without enabling global
   patching.

When both are active (``patch()`` followed by ``wrap()``), ``wrap()``
in ``flightdeck_sensor/__init__.py`` short-circuits and returns the
client unchanged because the resource classes are already patched.
``wrap()`` followed by ``patch()`` is safe too: :class:`SensorMessages`
calls the resource's original methods, so a wrapped client is metered
exactly once. When the resource class overrides a patched method and
calls ``super()``, the proxy resolves the override and runs it under
the outer-call mark, so the patched base method it re-enters passes
through instead of reporting the request a second time. That mark owns
the Anthropic SDK's calls only: an OpenAI or google-genai call the
override makes is policed and reported as a call of its own, while
another Anthropic call it makes besides ``super()`` passes through
unreported. An override
that defers its ``super()`` call into an object it returns (a context
manager's ``__enter__``) runs outside the mark and is still reported
twice.

Platform attribution: every ``post_call`` carries the platform the
client talks to under ``provider_metadata.platform`` (``anthropic``,
``bedrock``, ``vertex``, ``google-cloud``, ``foundry``, ``aws``,
``bedrock-mantle``, or
the bare host of a gateway the caller pointed the SDK at), read from
``client.base_url.host`` and nothing else.

Interception hierarchy for resource-level patching::

    Messages._flightdeck_patched         ← {"create": orig, "stream": orig, "parse": orig}
    Messages.create / stream / parse     ← _intercepting_method
      └── on call with an active session:
            SensorMessages(resource, session, provider).<name>(**kwargs)
            (provider carries capture_prompts + the client's platform)

Interception hierarchy for per-instance wrapping::

    SensorAnthropic (wraps any anthropic BaseClient)
      ├── @property messages  →  SensorMessages
      │   ├── create()        →  call() / call_async(); with stream=True the
      │   │                       stream guard (call_stream / call_stream_async);
      │   │                       on the streaming view a deferred proxy
      │   ├── stream()        →  call_stream() or call_stream_async()
      │   ├── parse()         →  call() / call_async()
      │   ├── with_raw_response / with_streaming_response
      │   │                   →  the SDK's own view classes built over this proxy
      │   └── __getattr__     →  pass-through
      ├── @property beta      →  SensorBeta            (wrap() parity with patch())
      │   └── @property messages → SensorMessages
      ├── with_options()      →  new SensorAnthropic
      ├── with_raw_response   →  _SensorClientView (messages / beta.messages
      ├── with_streaming_response → go through the proxies above)
      └── __getattr__         →  pass-through
"""

from __future__ import annotations

import functools
import inspect
import logging
import types
from typing import TYPE_CHECKING, Any

from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.interceptor import base, raw_views
from flightdeck_sensor.interceptor.platform import (
    PLATFORM_ANTHROPIC,
    PLATFORM_VERTEX,
    endpoint_of,
)
from flightdeck_sensor.providers._access import UNREADABLE, ParsedRawResponse, is_raw_stream
from flightdeck_sensor.providers.anthropic import AnthropicProvider

if TYPE_CHECKING:
    from collections.abc import Callable

    from flightdeck_sensor.core.session import Session

_log = logging.getLogger("flightdeck_sensor.interceptor.anthropic")


# ----------------------------------------------------------------------
# Captured class references
# ----------------------------------------------------------------------
#
# These are captured at module import time, BEFORE patch() can run, so
# isinstance() checks below survive any later mutation of the
# ``anthropic`` module attributes. The resource classes are the patch
# targets; the client classes serve the ``wrap()`` detection and the
# sync / async split.
#
# Wrapped in try/except so this module can still be imported when
# ``anthropic`` is not installed (e.g. ``flightdeck-sensor[openai]``
# only installs).

# The lowest SDK release supported: 0.86 has published advisories that
# 0.87.0 fixes. The matrix is run against 0.94. An installed SDK without
# the resource layout imported below (the Messages resource modules, their
# parse method, the Bedrock and Vertex beta resources and the raw-response
# header) is reported once, at import, rather than silently left unmetered.
_MIN_SDK_VERSION = "0.87"

try:
    import anthropic as _anthropic_module
except ImportError:
    _anthropic_module = None  # type: ignore[assignment]

try:
    if _anthropic_module is None:
        raise ImportError("anthropic is not installed")
    from anthropic._base_client import AsyncAPIClient as _OrigAsyncAPIClientImported
    from anthropic._base_client import BaseClient as _OrigBaseClientImported
    from anthropic.resources.beta.messages.messages import (
        AsyncMessages as _OrigAsyncBetaMessagesImported,
    )
    from anthropic.resources.beta.messages.messages import (
        Messages as _OrigBetaMessagesImported,
    )
    from anthropic.resources.messages.messages import (
        AsyncMessages as _OrigAsyncMessagesImported,
    )
    from anthropic.resources.messages.messages import (
        Messages as _OrigMessagesImported,
    )

    _OrigAnthropic: type | None = _anthropic_module.Anthropic
    _OrigAsyncAnthropic: type | None = _anthropic_module.AsyncAnthropic
    # Every SDK client -- first-party, Bedrock, Vertex, Foundry, AWS,
    # Mantle -- derives from BaseClient; the async ones from
    # AsyncAPIClient. These two references drive wrap() detection and
    # the sync / async split for wrapped clients.
    _OrigBaseClient: type | None = _OrigBaseClientImported
    _OrigAsyncAPIClient: type | None = _OrigAsyncAPIClientImported
    _OrigMessages: type | None = _OrigMessagesImported
    _OrigAsyncMessages: type | None = _OrigAsyncMessagesImported
    _OrigBetaMessages: type | None = _OrigBetaMessagesImported
    _OrigAsyncBetaMessages: type | None = _OrigAsyncBetaMessagesImported
    _ANTHROPIC_AVAILABLE = True
except ImportError as _layout_error:
    _OrigAnthropic = None
    _OrigAsyncAnthropic = None
    _OrigBaseClient = None
    _OrigAsyncAPIClient = None
    _OrigMessages = None
    _OrigAsyncMessages = None
    _OrigBetaMessages = None
    _OrigAsyncBetaMessages = None
    _ANTHROPIC_AVAILABLE = False
    if _anthropic_module is not None:
        log_fault(
            _log,
            f"find the Messages resource layout the sensor patches in anthropic "
            f"{getattr(_anthropic_module, '__version__', '?')} (needs "
            f"anthropic>={_MIN_SDK_VERSION}); Anthropic calls are not metered",
            _layout_error,
        )

# The Bedrock and Vertex clients hand out their own beta ``messages``
# resource: a fresh class that copies the first-party beta methods it
# supports as plain class attributes (``create = FirstPartyMessagesAPI
# .create``; Vertex also ``stream``), so patching the first-party class
# never reaches them and they are patched in their own right. Captured
# separately so an SDK that drops these private modules still leaves the
# first-party patch intact; the layout canary test pins their presence.
_PLATFORM_BETA_TARGETS: tuple[tuple[type, bool], ...] = ()
if _ANTHROPIC_AVAILABLE:
    try:
        from anthropic.lib.bedrock import _beta_messages as _bedrock_beta_messages
        from anthropic.lib.vertex import _beta_messages as _vertex_beta_messages

        _PLATFORM_BETA_TARGETS = (
            (_bedrock_beta_messages.Messages, False),
            (_bedrock_beta_messages.AsyncMessages, True),
            (_vertex_beta_messages.Messages, False),
            (_vertex_beta_messages.AsyncMessages, True),
        )
    except (ImportError, AttributeError) as _beta_layout_error:
        log_fault(
            _log,
            f"find the Bedrock and Vertex beta resources the sensor patches in anthropic "
            f"{getattr(_anthropic_module, '__version__', '?')} (needs "
            f"anthropic>={_MIN_SDK_VERSION}); beta.messages calls on those clients are not metered",
            _beta_layout_error,
        )


# Sentinel attribute on a patched resource class, holding the original
# methods so unpatch can restore them and SensorMessages can bypass the
# patched ones.
_PATCHED_SENTINEL = "_flightdeck_patched"

# The intercepting methods each resource class was last patched with,
# with the originals they wrap: patching a class whose methods are still
# those originals installs these same methods again. A raw or streaming
# view built while the class was patched holds a bound intercepting method
# (langchain-anthropic sends every request through
# ``messages.with_raw_response``, built once per client), and a method
# steps aside whenever the class no longer resolves to it, so fresh
# methods on a re-patch would leave every such view unmetered for good
# after ``teardown()`` and a new ``init()``.
#
# A module-level dict that the patch functions write to, which the code
# otherwise avoids, fits here: the patch it records is itself
# process-wide state on the SDK's classes, it holds one entry per
# resource class (the handful _resource_targets() names), and patch(),
# unpatch() and the import hook write it only under the sensor's patch
# lock, as they write the classes. A direct call of
# patch_anthropic_classes() is as thread-safe as that class mutation.
_INSTALLED: dict[type, tuple[dict[str, Callable[..., Any]], dict[str, Any]]] = {}

# The resource methods that send an inference request. count_tokens,
# batches and tool_runner are not patched: count_tokens is the sensor's
# own estimator and makes no inference call, batches is asynchronous
# offline work with its own billing, and tool_runner drives the loop
# through create / stream, which are already intercepted.
_PATCHED_METHODS = ("create", "stream", "parse")


def platform_of(client: Any) -> str:
    """The platform a client talks to (see
    :func:`flightdeck_sensor.interceptor.platform.endpoint_of`), else
    :data:`PLATFORM_ANTHROPIC` when the client exposes no usable host."""
    return endpoint_of(client, PLATFORM_ANTHROPIC).platform


def _is_async_client(client: Any) -> bool:
    """Detect an async Anthropic client using the captured class reference.

    Uses ``_OrigAsyncAPIClient`` (captured at module import time) so the
    isinstance check survives ``patch()`` mutating module attributes,
    and so every async client class (``AsyncAnthropicBedrock``,
    ``AsyncAnthropicVertex``, ...) is recognised, not only
    ``AsyncAnthropic``.
    """
    if _OrigAsyncAPIClient is None:
        return False
    return isinstance(client, _OrigAsyncAPIClient)


def _provider_for(client: Any, session: Session) -> AnthropicProvider:
    endpoint = endpoint_of(client, PLATFORM_ANTHROPIC)
    return AnthropicProvider(
        capture_prompts=session.config.capture_prompts,
        platform=endpoint.platform,
        local=endpoint.local,
        inference_scope=_vertex_scope(client, endpoint.platform),
    )


def _vertex_scope(client: Any, platform: str) -> str | None:
    """``global`` or ``regional`` for a Vertex AI client, from the region
    it was configured with (``AnthropicVertex(region=...)``, defaulting
    to ``CLOUD_ML_REGION``); ``None`` for every other platform."""
    if platform != PLATFORM_VERTEX:
        return None
    region = getattr(client, "region", None)
    if not isinstance(region, str) or not region:
        return None
    return "global" if region == "global" else "regional"


# ----------------------------------------------------------------------
# Raw and streaming views (see interceptor/raw_views.py)
# ----------------------------------------------------------------------


def _is_sdk_stream(obj: Any) -> bool:
    if _anthropic_module is None:
        return False
    return is_raw_stream(obj, (_anthropic_module.Stream, _anthropic_module.AsyncStream))


# ----------------------------------------------------------------------
# Resource proxies
# ----------------------------------------------------------------------


class SensorMessages(base.SessionProxy):
    """Proxy for the ``messages`` resource on an Anthropic client.

    Intercepts ``create()``, ``stream()`` and ``parse()`` -- everything
    else passes through. Always calls the resource's *original* methods,
    so it meters exactly once whether or not the resource class is
    patched. The proxy a ``wrap()``-built client hands out follows the
    active session (see :class:`base.FollowSession`).
    """

    def __init__(
        self,
        real_messages: Any,
        session: Session,
        provider: AnthropicProvider,
        *,
        is_async: bool = False,
        originals: dict[str, Callable[..., Any]] | None = None,
        follow: base.FollowSession | None = None,
    ) -> None:
        super().__init__(real_messages, session, provider, is_async=is_async, follow=follow)
        # The original methods of the patched class whose wrapper built
        # this proxy, so the call reaches the SDK's own method directly
        # even when the resource's class overrides it (an override that
        # calls super() re-enters the wrapper; resolving through the
        # instance again would recurse).
        self._originals = originals

    def _method(self, name: str) -> Any:
        """The resource's own ``name`` method, bypassing the resource-level
        patch. The wrapper that built this proxy hands over the originals
        of its class; a proxy built by ``wrap()`` finds the class that
        defines the method along the MRO (Foundry hands out subclasses of
        the patched classes) and binds its stored original when that
        class is patched, else reads the method as usual. That last case
        can be a subclass override that calls ``super()`` into a patched
        base method, so it runs under the outer-call mark: this proxy
        already meters the call and the patched base passes through."""
        sdk_method = self._sdk_method(name)
        if sdk_method is not None:
            return sdk_method
        return _under_outer_mark(getattr(self._real, name))

    def _sdk_method(self, name: str) -> Any:
        """The SDK's own ``name`` method of the resource, as an
        unsensored call reaches it: the original a patched class stored,
        else ``None`` when the class is not patched along the MRO (see
        :meth:`_method`, which then reads the method as usual)."""
        if self._originals is not None and name in self._originals:
            return types.MethodType(self._originals[name], self._real)
        for klass in type(self._real).__mro__:
            if name not in klass.__dict__:
                continue
            originals = klass.__dict__.get(_PATCHED_SENTINEL)
            if isinstance(originals, dict) and name in originals:
                return types.MethodType(originals[name], self._real)
            break
        return None

    def _deferred(
        self, real_fn: Any, kwargs: dict[str, Any], session: Session, provider: AnthropicProvider
    ) -> Any:
        """Send the request now, meter when the caller parses the response
        (see :class:`raw_views.DeferredResponse`). Pre-call policy runs
        before the request, as on every other path; a failing request
        emits ``llm_error`` and re-raises."""
        return raw_views.send_deferred(
            real_fn,
            kwargs,
            session,
            provider,
            is_async=self._is_async,
            is_stream=_is_sdk_stream,
        )

    def _async_raw_read(
        self, real_fn: Any, kwargs: dict[str, Any], session: Session, provider: AnthropicProvider
    ) -> Any:
        """A call through an async client's raw view, metered like a plain
        call. From the 2.x SDKs the view returns an ``AsyncAPIResponse``
        whose ``parse()`` is a coroutine; its body is already read, so the
        sensor awaits that parse (no network, and the SDK caches the
        result for the caller's own ``parse()``), meters the parsed
        message and hands the caller the response itself. A body that
        fails to parse is metered with the estimate and without its
        content, and the caller's own ``parse()`` raises, exactly as
        without the sensor. A response
        with a synchronous ``parse()`` (the 0.x ``LegacyAPIResponse``) is
        metered as returned."""
        kept: dict[str, Any] = {}

        async def _read(**call_kwargs: Any) -> Any:
            response = await real_fn(**call_kwargs)
            parse = getattr(response, "parse", None)
            if not inspect.iscoroutinefunction(parse):
                return response
            kept["response"] = response
            headers = getattr(response, "headers", None)
            try:
                parsed = await parse()
            except Exception:
                # The caller's own parse() raises this, as it would without
                # the sensor; the call itself succeeded and is metered with
                # the estimate, as on the 0.x raw view.
                return ParsedRawResponse(UNREADABLE, headers)
            return ParsedRawResponse(parsed, headers)

        async def _call() -> Any:
            result = await base.call_async(_read, kwargs, session, provider)
            return kept.get("response", result)

        return _call()

    @base.SDKMethod
    def create(self, **kwargs: Any) -> Any:
        """Intercept messages.create() -- sync or async depending on client type.

        ``stream=True`` returns the SDK's raw event stream, so it takes
        the same guard as ``messages.stream()``: usage is metered from the
        ``message_start`` / ``message_delta`` events as they pass through,
        and the guard iterates like the SDK ``Stream`` with or without a
        ``with`` block. The async form returns a coroutine resolving to
        the guard, matching ``await client.messages.create(..., stream=True)``.

        A call through ``with_streaming_response`` (and one through
        ``with_raw_response`` with ``stream=True``, whose body is a stream
        the caller obtains from ``parse()``) is metered when the caller
        parses the response; a call through ``with_raw_response`` has its
        body read already and is metered like a plain call.
        """
        real_fn = self._method("create")
        # A call the sensor already meters as its outer call's own (an SDK
        # subclass's override run under the mark, re-entering the patched
        # base method): hand it to the SDK untouched (see
        # base.outer_call_owns). A call made under a litellm call's mark is
        # never litellm's own: litellm sends nothing through this SDK.
        if base.outer_call_owns("anthropic"):
            return real_fn(**kwargs)
        return self._call(
            lambda call_kwargs, target: self._create(real_fn, call_kwargs, target),
            kwargs,
            self._sdk_method("create") or self._real.create,
        )

    def _create(
        self, real_fn: Any, kwargs: dict[str, Any], target: tuple[Session, Any] | None
    ) -> Any:
        """``create`` for the session and provider of ``target``; with none
        (no session to report to) the SDK gets the call untouched."""
        if target is None:
            return real_fn(**kwargs)
        session, provider = target
        if raw_views.body_unread(kwargs):
            return self._deferred(real_fn, kwargs, session, provider)
        if raw_views.raw_response_mode(kwargs) in raw_views.RAW_MODES_READ and self._is_async:
            return self._async_raw_read(real_fn, kwargs, session, provider)
        if kwargs.get("stream"):
            # Opened eagerly: the unguarded SDK sends the request inside
            # create(), so provider errors must surface here, not at the
            # first iteration.
            if self._is_async:

                async def _async_stream_create() -> base.GuardedAsyncStream:
                    guard = base.call_stream_async(real_fn, kwargs, session, provider)
                    return await guard.open()

                return _async_stream_create()
            return base.call_stream(real_fn, kwargs, session, provider).open()
        if self._is_async:
            return base.call_async(real_fn, kwargs, session, provider)
        return base.call(real_fn, kwargs, session, provider)

    @base.SDKMethod
    def stream(self, **kwargs: Any) -> Any:
        """Intercept messages.stream() -- returns a guarded context manager.

        Sync ``messages.stream`` returns a :class:`base.StreamManager`
        whose ``with`` gives a :class:`base.GuardedStream`; async
        ``AsyncAnthropic.messages.stream`` returns a
        :class:`base.AsyncStreamManager` whose ``async with`` gives a
        :class:`base.GuardedAsyncStream`. Each manager has the SDK
        manager's protocol and name and nothing more, so it is not
        iterable before it is entered, as the SDK's is not. Each entry
        reports to the session :meth:`_entry_target` finds then.
        """
        real_fn = self._method("stream")
        # As for create(): an outer call's own goes to the SDK untouched.
        # With no session now, the request still goes out only
        # on entry: a following proxy (wrap()'s) may find a session then,
        # so it hands back the sensor's manager all the same.
        if base.outer_call_owns("anthropic"):
            return real_fn(**kwargs)
        at_call = self._target()
        if at_call is None and not self._sends_later_to_follow():
            return real_fn(**kwargs)
        return _stream_helper(
            real_fn,
            self._sdk_method("stream") or self._real.stream,
            kwargs,
            at_call,
            self._entry_target,
            is_async=self._is_async,
        )

    def _entry_target(self) -> tuple[Session, AnthropicProvider] | None:
        """The session and provider an entry of a manager this proxy's
        ``stream()`` returned reports to, found as a call made through
        this proxy at that moment finds them: the class patch's (see
        :func:`_class_patch_entry_target`), or this proxy's own target
        for one ``wrap()`` built (see :meth:`base.SessionProxy._target`);
        ``None`` (the SDK's own entry) for an outer call's own."""
        if self._originals is None:
            return None if base.outer_call_owns("anthropic") else self._target()
        return _class_patch_entry_target(self._real, (self._session, self._provider))

    @base.SDKMethod
    def parse(self, **kwargs: Any) -> Any:
        """Intercept messages.parse() (structured output): a plain call
        whose response is a parsed ``Message`` subclass, so usage, content
        and tool calls come out as for ``create()``. Through the
        streaming view it is deferred like ``create()``."""
        real_fn = self._method("parse")
        # As for create(): an outer call's own goes to the SDK untouched.
        if base.outer_call_owns("anthropic"):
            return real_fn(**kwargs)
        return self._call(
            lambda call_kwargs, target: self._parse(real_fn, call_kwargs, target),
            kwargs,
            self._sdk_method("parse") or self._real.parse,
        )

    def _parse(
        self, real_fn: Any, kwargs: dict[str, Any], target: tuple[Session, Any] | None
    ) -> Any:
        """``parse`` for the session and provider of ``target`` (see
        :meth:`_create`)."""
        if target is None:
            return real_fn(**kwargs)
        session, provider = target
        raw_mode = raw_views.raw_response_mode(kwargs)
        if raw_mode == raw_views.RAW_MODE_STREAM:
            return self._deferred(real_fn, kwargs, session, provider)
        if raw_mode in raw_views.RAW_MODES_READ and self._is_async:
            return self._async_raw_read(real_fn, kwargs, session, provider)
        if self._is_async:
            return base.call_async(real_fn, kwargs, session, provider)
        return base.call(real_fn, kwargs, session, provider)

    @property
    def with_raw_response(self) -> Any:
        """The SDK's raw view built over this proxy, so a wrapped
        client's ``messages.with_raw_response.create`` is metered."""
        return type(self._real.with_raw_response)(self)

    @property
    def with_streaming_response(self) -> Any:
        """The SDK's streaming view built over this proxy; its
        ``create`` is metered when the caller parses the response."""
        return type(self._real.with_streaming_response)(self)

    def __getattr__(self, name: str) -> Any:
        # Pass through: batches, count_tokens, etc.
        return getattr(self._real, name)


class SensorBeta(base.SessionProxy):
    """Proxy for ``client.beta`` on any Anthropic client.

    Mirrors :class:`SensorMessages` for the beta path so ``wrap()``
    has full parity with ``patch()`` for ``beta.messages.create()``,
    ``.stream()`` and ``.parse()`` calls. Without this wrapper, code that
    did ``client = wrap(anthropic.Anthropic())`` and then
    ``client.beta.messages.create(...)`` bypassed the sensor entirely.

    Pass-through for any other ``beta.*`` attribute the SDK exposes;
    only ``beta.messages`` is intercepted because that is the only
    LLM-inference entry point on the beta surface.
    """

    @property
    def messages(self) -> SensorMessages:
        """Return a :class:`SensorMessages` proxy for ``beta.messages``."""
        return SensorMessages(
            self._real.messages,
            self._session,
            self._provider,
            is_async=self._is_async,
            follow=self._follow,
        )

    def __getattr__(self, name: str) -> Any:
        # Pass through: prompt_caching, models, etc.
        return getattr(self._real, name)


class _SensorClientView:
    """``client.with_raw_response`` / ``client.with_streaming_response`` on
    a wrapped client: ``messages`` and ``beta.messages`` resolve to the
    corresponding view of the sensor proxies, so the raw and streaming
    paths are metered; everything else proxies to the SDK's own view."""

    def __init__(self, sensor_client: SensorAnthropic, view: str) -> None:
        self._sensor_client = sensor_client
        self._view = view

    @property
    def messages(self) -> Any:
        return getattr(self._sensor_client.messages, self._view)

    @property
    def beta(self) -> _SensorClientView:
        return _SensorBetaView(self._sensor_client, self._view)

    def __getattr__(self, name: str) -> Any:
        return getattr(getattr(self._sensor_client._client, self._view), name)


class _SensorBetaView(_SensorClientView):
    """``client.with_raw_response.beta`` on a wrapped client."""

    @property
    def messages(self) -> Any:
        return getattr(self._sensor_client.beta.messages, self._view)

    def __getattr__(self, name: str) -> Any:
        return getattr(getattr(self._sensor_client._client, self._view).beta, name)


class SensorAnthropic(base.SessionProxy):
    """Proxy for any Anthropic SDK client (``anthropic.Anthropic``,
    ``AsyncAnthropic``, ``AnthropicBedrock``, ``AnthropicVertex``, ...).

    ``.messages`` is a ``@property`` -- this is how interception works.
    ``__getattr__`` delegates everything else (api_key, base_url, etc.)
    to the wrapped client untracked.

    With ``follow`` (what ``wrap()`` builds) each call reports to the
    session active when it is made, and with none goes to the SDK
    untouched (see :class:`base.FollowSession`).
    """

    def __init__(
        self,
        client: Any,
        session: Session,
        provider: AnthropicProvider | None = None,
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

    @property
    def messages(self) -> SensorMessages:
        """Return a :class:`SensorMessages` proxy that intercepts create/stream/parse."""
        return SensorMessages(
            self._client.messages,
            self._session,
            self._provider,
            is_async=self._is_async,
            follow=self._follow,
        )

    @property
    def beta(self) -> SensorBeta:
        """Return a :class:`SensorBeta` proxy so ``client.beta.messages``
        is intercepted on the ``wrap()`` code path too."""
        return SensorBeta(
            self._client.beta,
            self._session,
            self._provider,
            is_async=self._is_async,
            follow=self._follow,
        )

    def with_options(self, **kwargs: Any) -> SensorAnthropic:
        """Return a new SensorAnthropic wrapping a client with updated options."""
        new_client = self._client.with_options(**kwargs)
        return SensorAnthropic(
            new_client, self._session, self._provider, follow=self._follow is not None
        )

    @property
    def with_raw_response(self) -> _SensorClientView:
        """The raw view: ``.messages.create`` returns the SDK's
        raw response and is metered like a plain call."""
        return _SensorClientView(self, "with_raw_response")

    @property
    def with_streaming_response(self) -> _SensorClientView:
        """The streaming view: ``.messages.create`` is metered
        when the caller parses the response."""
        return _SensorClientView(self, "with_streaming_response")

    def __getattr__(self, name: str) -> Any:
        # Pass through: api_key, base_url, _client, etc.
        return getattr(self._client, name)


# ----------------------------------------------------------------------
# Resource-level patching
# ----------------------------------------------------------------------


def _current_session() -> Session | None:
    """Lazy lookup of the active flightdeck_sensor session.

    Imported lazily to avoid the circular import that would arise from
    a top-level ``from flightdeck_sensor import _session`` -- this
    interceptor module is itself imported by ``flightdeck_sensor/
    __init__.py``.
    """
    import flightdeck_sensor

    return flightdeck_sensor._session


def _stream_helper(
    real_fn: Any,
    sdk_fn: Any,
    kwargs: dict[str, Any],
    at_call: tuple[Session, AnthropicProvider] | None,
    entry_target: Callable[[], tuple[Session, AnthropicProvider] | None],
    *,
    is_async: bool,
) -> Any:
    """``messages.stream()`` through the sensor (see
    :func:`base.call_stream_helper`): ``at_call`` is the session active
    now, if any, and ``entry_target`` finds the one each entry reports
    to. The arguments are bound against the SDK's signature (``sdk_fn``)
    first, so an argument error raises at the call before the sensor
    reads anything. The SDK's ``stream()`` (``real_fn``) is then called
    now, as the caller calls it; it builds its request now or on entry,
    as its release does, and sends it on entry, which is when the session
    is found, the policy checked and the pre_call emitted (see
    :class:`base.StreamHelperCall`)."""
    base.check_signature(sdk_fn, **kwargs)
    return base.call_stream_helper(
        real_fn,
        kwargs,
        at_call,
        entry_target,
        receiver=AnthropicProvider.name,
        is_async=is_async,
    )


def _class_patch_entry_target(
    resource: Any, bound: tuple[Session, AnthropicProvider] | None
) -> tuple[Session, AnthropicProvider] | None:
    """The session and provider an entry of a manager the class patch's
    ``stream()`` returned reports to: the session active at the entry,
    as for a call made then, with ``None`` (the SDK's own entry) when
    there is none, the entry is an outer call's own (see
    ``base.outer_call_owns``) or the class has been unpatched. ``bound``
    is the session the call was made in, whose provider is reused when it
    is still the active one."""
    if base.outer_call_owns("anthropic"):
        return None
    session = _current_session()
    if session is None or not _patched(type(resource)):
        return None
    if bound is not None and bound[0] is session:
        return bound
    return session, _provider_for(getattr(resource, "_client", None), session)


def _patched(cls: type) -> bool:
    """Whether the resource class, or a base of it, carries the class
    patch."""
    return any(_PATCHED_SENTINEL in klass.__dict__ for klass in cls.__mro__)


def _installed(cls: type, name: str, wrapper: Any) -> bool:
    """Whether ``wrapper`` is still installed as ``name`` on the resource's
    class or one of its bases. A view built while patched keeps a bound
    reference to the wrapper, which must step aside once ``unpatch`` has
    restored the original; a subclass that overrides the method and
    reaches the wrapper through ``super()`` still finds it on the base."""
    return any(klass.__dict__.get(name) is wrapper for klass in cls.__mro__)


def _owns_anthropic(sdk: str) -> bool:
    """The ``owns`` of the mark an override runs under: the Anthropic SDK's
    calls only."""
    return sdk == "anthropic"


def _under_outer_mark(fn: Any) -> Any:
    """``fn`` run under the outer-call mark (see ``base.outer_intercept``),
    including the await of a coroutine it returns, so a patched resource
    method it reaches hands the call to the SDK untouched. The mark owns
    the Anthropic SDK's calls only: a call the override makes through
    another SDK (OpenAI, google-genai) is an ordinary call, policed and
    reported; another Anthropic call it makes besides its ``super()``
    call is handed through as well. An override that returns something
    else (a context manager or generator) and calls ``super()`` only
    later, when that object is used, runs outside the mark, and that
    request is reported twice."""

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        mark = base.OuterCall(owns=_owns_anthropic)
        with base.outer_intercept(mark):
            result = fn(*args, **kwargs)
        if inspect.iscoroutine(result):
            pending = result

            async def _awaited() -> Any:
                with base.outer_intercept(mark):
                    return await pending

            return _awaited()
        return result

    return run


# The methods of an async resource class that return a coroutine, whose
# request goes out when it is awaited (``stream`` hands back its manager
# at once, and sends on entry through ``create``).
_AWAITED_METHODS = frozenset({"create", "parse"})


def _intercepting_method(
    name: str, originals: dict[str, Callable[..., Any]], *, is_async: bool
) -> Any:
    """The replacement for a resource method: with an active session the
    call goes through a :class:`SensorMessages` built over the resource,
    unless it is an outer call's own, already metered (see
    ``base.outer_call_owns``), and that proxy
    calls the class's original (handed over in ``originals``, so a
    subclass override that reaches here through ``super()`` is not
    re-entered); with no session, or once the class has been unpatched,
    it is the original, untouched (except ``stream``, whose manager sends
    on entry and so finds its session then, see
    :class:`base.StreamHelperCall`), so a client built before ``init()``
    is metered as soon as a session exists, nothing is cached in an
    unmetered state, and a view that captured the wrapper stops metering
    with ``unpatch``. On an async resource, ``create`` and ``parse`` read
    the session when their coroutine is awaited, the moment the request
    goes out, so a coroutine (or an async streaming view) created under
    one session and awaited after ``teardown()`` or in the next session
    is matched to the session active then."""
    original = originals[name]

    def _proxy(resource: Any, session: Session) -> SensorMessages:
        client = getattr(resource, "_client", None)
        return SensorMessages(
            resource,
            session,
            _provider_for(client, session),
            is_async=is_async,
            originals=originals,
        )

    if is_async and name in _AWAITED_METHODS:

        async def _send(resource: Any, kwargs: dict[str, Any]) -> Any:
            session = _current_session()
            # As for the sync method below, read when the request goes out.
            if (
                session is None
                or base.outer_call_owns("anthropic")
                or not _installed(type(resource), name, installed)
            ):
                return await original(resource, **kwargs)
            return await getattr(SensorMessages, name)(_proxy(resource, session), **kwargs)

        def awaited(self: Any, **kwargs: Any) -> Any:
            # The SDK checks the arguments now, when the call is made, as
            # it does unsensored; the request waits for the await.
            base.check_arguments(types.MethodType(original, self), kwargs)
            return _send(self, kwargs)

        # A plain function for ``create`` (the SDK's own is a synchronous
        # wrapper returning the coroutine) and a coroutine-function-like
        # one for ``parse`` (an ``async def``): each introspects as the
        # SDK's method does.
        installed = base.like_sdk(original, awaited)
        return installed

    @functools.wraps(original)
    def method(self: Any, **kwargs: Any) -> Any:
        # An outer call's own, which the sensor already meters (see
        # base.outer_call_owns), or the class was unpatched: the original
        # runs untouched.
        if base.outer_call_owns("anthropic") or not _installed(type(self), name, method):
            return original(self, **kwargs)
        session = _current_session()
        if session is None:
            if name != "stream":
                # No session: the request goes out now, untouched.
                return original(self, **kwargs)
            # A manager sends its request on entry, which may come under a
            # session: the sensor's manager finds it then.
            sdk_stream = types.MethodType(original, self)
            return _stream_helper(
                sdk_stream,
                sdk_stream,
                kwargs,
                None,
                functools.partial(_class_patch_entry_target, self, None),
                is_async=is_async,
            )
        # The proxy is this call's own, so its method is called through the
        # class, not shaped like the SDK's (see base.SDKMethod): the caller
        # holds this method, which carries the SDK's own shape.
        return getattr(SensorMessages, name)(_proxy(self, session), **kwargs)

    return method


def _resource_targets() -> tuple[tuple[Any, bool], ...]:
    """The resource classes the patch installs on: the four first-party
    ones plus the Bedrock / Vertex beta resources (see
    ``_PLATFORM_BETA_TARGETS``)."""
    return (
        (_OrigMessages, False),
        (_OrigAsyncMessages, True),
        (_OrigBetaMessages, False),
        (_OrigAsyncBetaMessages, True),
        *_PLATFORM_BETA_TARGETS,
    )


def is_patched() -> bool:
    """Whether the resource-level patch is installed."""
    return _OrigMessages is not None and _PATCHED_SENTINEL in _OrigMessages.__dict__


def patch_anthropic_classes(quiet: bool = False) -> None:
    """Resource-level patch of ``Messages`` / ``AsyncMessages`` and the
    beta ``Messages`` / ``AsyncMessages`` classes.

    Idempotent: a second call is a no-op. Safe to invoke from
    ``flightdeck_sensor.patch()``.

    For each of the four classes:

    1. Check ``_flightdeck_patched`` in ``cls.__dict__`` -- if present, skip.
    2. Capture the original ``create``, ``stream`` and ``parse``
       functions from ``cls.__dict__``.
    3. Store them on ``cls._flightdeck_patched`` so
       :func:`unpatch_anthropic_classes` can restore them and
       :class:`SensorMessages` can call them directly.
    4. Replace each with an intercepting method bound to the async-ness
       of that class.

    No client class is touched: every client hands out instances of
    these four classes (or subclasses of them), however it builds them.
    Clients and resources that already exist are covered from the next
    call on, since the methods live on the class. The one exception is
    a raw or streaming view (``messages.with_raw_response`` /
    ``with_streaming_response``) first touched before ``patch()``: the
    SDK binds the resource method when it builds the view, so such a
    view keeps the unpatched method and is not metered.

    If ``anthropic`` is not installed this is a silent no-op.
    """
    if not _ANTHROPIC_AVAILABLE:
        if not quiet:
            _log.debug("anthropic not installed; skipping patch")
        return
    for cls, is_async in _resource_targets():
        _patch_one_resource(cls, is_async=is_async, quiet=quiet)


def _patch_one_resource(cls: Any, *, is_async: bool, quiet: bool) -> None:
    """Patch one resource class. Internal helper."""
    if _PATCHED_SENTINEL in cls.__dict__:
        return  # already patched, idempotent no-op

    originals: dict[str, Callable[..., Any]] = {}
    for name in _PATCHED_METHODS:
        original = cls.__dict__.get(name)
        if not callable(original):
            # Expected on the platform beta resources, which carry only
            # the methods their platform supports.
            _log.debug("patch: %s has no '%s' method; skipping it", cls.__name__, name)
            continue
        originals[name] = original

    installed = _INSTALLED.get(cls)
    if installed is not None and installed[0] == originals:
        originals, methods = installed
    else:
        methods = {
            name: _intercepting_method(name, originals, is_async=is_async) for name in originals
        }
        _INSTALLED[cls] = (originals, methods)
    setattr(cls, _PATCHED_SENTINEL, originals)
    for name, method in methods.items():
        setattr(cls, name, method)

    if not quiet:
        _log.info("Patched %s.%s", cls.__name__, " / ".join(originals))


def unpatch_anthropic_classes() -> None:
    """Reverse :func:`patch_anthropic_classes`. Idempotent.

    Restores the original methods on each resource class and removes
    the ``_flightdeck_patched`` sentinel. Because the patch lives on
    the class, every existing resource reverts at once, and a view
    built while patched (``client.messages.with_raw_response``), which
    keeps a bound reference to the intercepting method, passes its
    calls straight through from then on: that method steps aside
    whenever the class no longer resolves to it. Patching the class again
    installs the same methods, so that view meters again.
    """
    if not _ANTHROPIC_AVAILABLE:
        return
    for cls, _is_async in _resource_targets():
        _unpatch_one_resource(cls)


def _unpatch_one_resource(cls: Any) -> None:
    """Unpatch a single resource class. Internal helper."""
    originals = cls.__dict__.get(_PATCHED_SENTINEL)
    if not isinstance(originals, dict):
        return  # not patched, idempotent no-op
    for name, original in originals.items():
        setattr(cls, name, original)
    delattr(cls, _PATCHED_SENTINEL)
