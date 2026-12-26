"""Session lifecycle management for flightdeck-sensor.

A ``Session`` represents one running instance of an agent.  It holds the
sensor configuration, registers process-exit handlers, and posts lifecycle
events to the control plane.
"""

from __future__ import annotations

import atexit
import collections
import concurrent.futures
import dataclasses
import json
import logging
import os
import signal
import socket
import threading
import time
import urllib.request
import uuid
import weakref
from contextvars import ContextVar
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from flightdeck_sensor.core import context as _runtime_context
from flightdeck_sensor.core.agent_id import derive_agent_id
from flightdeck_sensor.core.exceptions import DirectiveError
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.core.types import (
    Directive,
    DirectiveAction,
    DirectiveContext,
    DirectiveRegistration,
    EventType,
    MCPServerFingerprint,
    SensorConfig,
    SessionState,
    StatusResponse,
    SubagentMessage,
    SubagentScope,
    TokenUsage,
)

# Imported with this module, not on first use: a signal's shutdown settles
# the open streams on the drain thread, and nothing there may load a
# module. A first import can wait for one the interrupted code is in the
# middle of, and runs module code; a dataclass definition calls exec(),
# which on CPython clears the flag that gives a process ended by an
# unhandled KeyboardInterrupt its SIGINT exit status.
from flightdeck_sensor.interceptor import base as _interceptor_base

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextvars import Token

    from flightdeck_sensor.transport.client import ControlPlaneClient, DrainShutdown, EventQueue

_log = logging.getLogger("flightdeck_sensor.core.session")

# The child session whose work is running in this context, set by a
# framework wrap around the child's steps (Session.enter_subagent_scope).
# A context variable, so it follows the child's asyncio tasks and any
# thread started with a copied context, and nothing else. It records
# which child a model response's tool calls belong to; the events
# themselves stay on the sensor's session.
_ACTIVE_SUBAGENT_SCOPE: ContextVar[SubagentScope | None] = ContextVar(
    "flightdeck_subagent_scope", default=None
)


# Operator-actionable session_start enrichment.
# These helpers populate sensor_version + interceptor_versions +
# policy_snapshot so the dashboard's triage workflow can answer
# "did this run under the buggy build" / "what policy was in effect
# at session start" without joining time-windowed log state by hand.
#
# All three helpers are best-effort: a missing dep / unreadable
# version metadata returns the safest empty result rather than
# breaking the session_start emission. Per Rule 28 (sensor fail-open).

# Frameworks the sensor knows about — version captured via
# importlib.metadata when installed in the agent's process.
_INTERCEPTOR_DEPS: tuple[str, ...] = (
    "anthropic",
    "openai",
    "google-genai",
    "litellm",
    "langchain",
    "langgraph",
    "llama-index-core",
    "crewai",
    "mcp",
)


def _route_sdk_directive(session_id: str, directive: Directive) -> bool:
    """Hand a directive for another session to the Agent SDK run it
    belongs to (the event queue's router). Imported on use: the
    interceptor module imports this one."""
    from flightdeck_sensor.interceptor.claude_agent_sdk import route_directive

    return route_directive(session_id, directive)


def _sensor_version() -> str:
    """flightdeck_sensor's __version__ (from package metadata).
    Returns empty string when the metadata can't be read (rare —
    editable installs in some pip versions)."""
    try:
        from importlib.metadata import version

        return version("flightdeck-sensor")
    except Exception:
        try:
            import flightdeck_sensor as _fs

            return getattr(_fs, "__version__", "")
        except Exception:
            return ""


def _collect_interceptor_versions() -> dict[str, str]:
    """Return ``{dep_name: version}`` for every framework the sensor
    has interceptors for that's installed in the current process.
    Uninstalled deps are silently omitted (the agent didn't import
    them, so the version is not operationally meaningful)."""
    out: dict[str, str] = {}
    try:
        from importlib.metadata import PackageNotFoundError, version
    except Exception:
        return out
    for dep in _INTERCEPTOR_DEPS:
        try:
            out[dep] = version(dep)
        except PackageNotFoundError:
            continue
        except Exception:
            continue
    return out


def _build_policy_snapshot(
    token_policy: Any,
    mcp_policy: Any,
) -> dict[str, Any]:
    """Snapshot the policy state in effect at session_start.

    Token-budget side: ``policy_id`` + ``scope`` are already captured
    in PolicyCache; pass through.

    MCP side: ``MCPPolicyCache`` exposes ``snapshot_identity()``
    when populated; returns ``{global_policy_id, flavor_policy_id,
    populated_at}``. Empty cache (preflight failed) returns ``{}``
    and the snapshot omits the mcp section.
    """
    snap: dict[str, Any] = {}
    try:
        if token_policy is not None and getattr(token_policy, "policy_id", None):
            snap["token_budget"] = {
                "policy_id": token_policy.policy_id,
                "scope": getattr(token_policy, "matched_policy_scope", None) or "",
            }
    except Exception:
        pass
    try:
        if mcp_policy is not None:
            ident = getattr(mcp_policy, "snapshot_identity", None)
            if callable(ident):
                mcp_snap = ident()
                if mcp_snap:
                    snap["mcp"] = mcp_snap
    except Exception:
        pass
    return snap


_PREFLIGHT_TIMEOUT_SECS = 1
# Custom directive handler timeout. SIGALRM-based wall-clock
# bound on user-supplied handlers so a hung handler cannot block the
# directive queue indefinitely. Note: this fires only on the main
# thread on Unix; the directive handler thread bypasses SIGALRM by
# design (directives run on their own queue and thread) and a hung handler stalls the
# directive queue but NOT event throughput.
_CUSTOM_DIRECTIVE_HANDLER_TIMEOUT_SECS = 5

# How long a SIGTERM / SIGINT handler waits for the drain thread to send
# session_end before it passes the signal on. A reachable control plane
# takes the queued events and session_end in a fraction of this; past it,
# the drain thread is still finishing an event's POST that was under way,
# or waiting for a slow control plane, or briefly for locks the signal
# interrupted, and a signal whose default action ends the process is
# delivered again once session_end is out.
_SIGNAL_SHUTDOWN_WAIT_SECS = 2.0

# How often that handler re-checks whether an end() running on another
# thread has finished. It polls, like every wait in the handler, so that
# nothing it does can block on a lock; 10 ms is well under the time
# end()'s HTTP POSTs take.
_SIGNAL_WAIT_POLL_SECS = 0.01

# Per-(provider, request_id) retry-counter LRU bound. Eviction-on-overflow
# keeps memory flat for long-lived sessions making millions of calls; the
# counter only answers a short-window question ("did this retry chain give
# up"), so dropping the oldest entries is safe.
_RETRY_COUNTER_LRU_SIZE = 256

# Sub-agent message routing thresholds.
#
# Bodies up to ``SUBAGENT_INLINE_THRESHOLD_BYTES`` ride inline on the
# event payload's ``incoming_message`` / ``outgoing_message`` field
# and are projected into ``events.payload`` JSONB by the worker's
# BuildEventExtra. Bodies above the inline threshold but at or below
# ``SUBAGENT_HARD_CAP_BYTES`` route through the existing
# event_content path: the wire stub on the payload field becomes
# ``{has_content: True, content_bytes: <int>, captured_at: ...}``,
# the full body lands on the wire's PromptContent envelope under
# ``response`` (with ``provider="flightdeck-subagent"`` so the
# dashboard's content-fetch consumer disambiguates from LLM
# content), and the worker's existing InsertEventContent writes the
# event_content row.
#
# 8 KiB chosen to match the design-doc threshold and the typical
# upper bound for inter-agent messages we've seen empirically (CrewAI
# Task descriptions are usually a paragraph or two; LangGraph state
# dicts under a kilobyte for routing-style nodes). The hard cap at
# 2 MiB is the design-doc "abuse budget" — bodies above that are
# almost certainly someone dumping the entire conversation transcript
# or a binary-encoded artifact into a sub-agent message; we drop +
# warn rather than silently truncate so the operator notices.
SUBAGENT_INLINE_THRESHOLD_BYTES = 8 * 1024
SUBAGENT_HARD_CAP_BYTES = 2 * 1024 * 1024
# Discriminator the dashboard's content-fetch consumer reads to pick
# the sub-agent renderer over the LLM PromptViewer.
SUBAGENT_OVERFLOW_PROVIDER = "flightdeck-subagent"

# A signal or a signal_data key the sensor starts to send is added to
# tests/fixtures/session_signals.json first (ARCHITECTURE.md,
# session_signal). A unit test compares that list with every signal this
# package sends, named by a constant here or by a literal at the call.
#
# The session_signal a framework hand-off is reported as: the name the
# OTLP GenAI receiver gives the same fact, so a hand-off reads the same
# whichever of the two reported it.
SIGNAL_AGENT_HANDOFF = "agent_handoff"
# The session_signal a framework guardrail that fired is reported as: an
# input or output guardrail whose tripwire triggered, or a tool guardrail
# that refused a tool call's input or output.
SIGNAL_GUARDRAIL_TRIPWIRE = "guardrail_tripwire"


class GuardrailKind(StrEnum):
    """The ``kind`` a guardrail_tripwire signal names: which of the
    framework's guardrail families fired."""

    INPUT = "input"
    OUTPUT = "output"
    TOOL_INPUT = "tool_input"
    TOOL_OUTPUT = "tool_output"


# Every kind a guardrail_tripwire signal may name; any other is left out.
GUARDRAIL_KINDS = frozenset(GuardrailKind)

# The ``state`` a child sub-agent's session_end carries: closed when its
# work finished, error when it raised or was stopped.
SUBAGENT_STATE_CLOSED = "closed"
SUBAGENT_STATE_ERROR = "error"
# The keys of a child session_end's ``error`` block. The message is the
# exception's text, which can quote what the agent was working on (a
# tool's arguments, a model's reply), so it is sent only with
# capture_prompts on; the type is metadata and always sent.
SUBAGENT_ERROR_TYPE_KEY = "type"
SUBAGENT_ERROR_MESSAGE_KEY = "message"
# How long end() waits, in seconds, for child-session posts a framework
# wrap handed to a worker thread (a streamed run's last children closing)
# before it sends the session's own session_end: those posts are each one
# HTTP round trip, milliseconds on a healthy control plane, and a post
# still running when the client closes would be lost. 2 s matches the
# framework signals' post bound (HANDOFF_POST_TIMEOUT_SECS).
PENDING_CHILD_POSTS_WAIT_SECS = 2.0


def subagent_error(exc: BaseException) -> dict[str, str]:
    """A child sub-agent session_end's ``error`` block for ``exc``: its type
    and its message. :meth:`Session.emit_subagent_session_end` drops the
    message unless capture_prompts is on."""
    return {SUBAGENT_ERROR_TYPE_KEY: type(exc).__name__, SUBAGENT_ERROR_MESSAGE_KEY: str(exc)}


# The bound on each name in a framework signal's signal_data (an agent's
# or a guardrail's), in UTF-8 bytes: the receiver's bound on the same
# names, and the ingestion API's limit on a signal_data string, which
# would refuse the whole event over it.
HANDOFF_AGENT_NAME_MAX_BYTES = 256
# The bound on a framework signal's synchronous post, in seconds, for its
# one attempt: a hand-off or a guardrail fires mid-run, between two of an
# agent's steps, so a slow or unreachable control plane must not hold the
# agent there for the transport's 10 s timeout and retries. 2 s is the
# heartbeat poll's bound, well above a healthy round trip; a signal it
# cuts short is lost, as any event is when the control plane is
# unreachable.
HANDOFF_POST_TIMEOUT_SECS = 2.0


def _handoff_agent_label(name: object) -> str:
    """An agent name as a hand-off's ``signal_data`` carries it: trimmed,
    cut to :data:`HANDOFF_AGENT_NAME_MAX_BYTES` at a UTF-8 boundary and
    trimmed again, as the OTLP GenAI receiver labels the same names; ""
    for a name that is not a string or is empty. ``str.strip`` removes
    what Go's ``identity.TrimRole`` does: Unicode white space and the
    U+001C..U+001F separators."""
    if not isinstance(name, str):
        return ""
    # "replace" turns a lone surrogate, which UTF-8 cannot encode, into
    # "?"; "ignore" drops the partial character a cut leaves at the end.
    encoded = name.strip().encode("utf-8", "replace")[:HANDOFF_AGENT_NAME_MAX_BYTES]
    return encoded.decode("utf-8", "ignore").strip()


def _json_default(value: Any) -> Any:
    """``json.dumps`` fallback for a sub-agent message body. Framework
    state carries objects the json module cannot encode: LangChain
    messages and other pydantic models (dumped in JSON mode), dataclasses,
    sets and tuples, dates. Anything else is stored as its string form
    rather than dropping the whole body."""
    dump = None if isinstance(value, type) else getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dump(mode="json", warnings=False)
        except Exception:
            # A field pydantic cannot serialise (a lock, a client):
            # store the string form rather than drop the whole body.
            return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


class _SessionSignalHandler:
    """The SIGTERM / SIGINT handler a session installs: it ends the
    session (see :meth:`Session._on_signal`), then passes the signal on to
    ``previous``, the handler it replaced. Once the session has released
    it (:meth:`Session.release_process_hooks`), ``session`` is ``None`` and
    the handler only passes the signal on, so a handler left in a chain
    holds no ended session."""

    __slots__ = ("session", "previous")

    def __init__(self, session: Session, previous: Any) -> None:
        self.session: Session | None = session
        self.previous = previous

    def __call__(self, signum: int, frame: Any) -> None:
        session = self.session
        if session is None:
            _pass_signal_on(signum, frame, self.previous)
            return
        session._on_signal(signum, frame, self.previous)


def _pass_signal_on(signum: int, frame: Any, prev: Any) -> None:
    """Do with a signal what the handler the sensor replaced does: call
    it (Python's SIGINT handler raises KeyboardInterrupt), or, for the
    default action, restore it and raise the signal again, so the process
    ends the way it would have without the sensor."""
    if callable(prev):
        prev(signum, frame)
    elif prev == signal.SIG_DFL:
        signal.signal(signum, signal.SIG_DFL)
        signal.raise_signal(signum)


def _wait_until(done: Callable[[], bool], timeout: float) -> bool:
    """Poll ``done`` until it is true or ``timeout`` seconds pass; return
    its last value. For a signal handler, which must not block on a lock
    or an event the frame it interrupted may hold."""
    deadline = time.monotonic() + timeout
    while not done():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_SIGNAL_WAIT_POLL_SECS, remaining))
    return True


def _time_until(moment: float) -> float:
    """Seconds from now to ``moment`` (a ``time.monotonic()`` value), or
    0 once it has passed."""
    return max(moment - time.monotonic(), 0.0)


def _lock_comes_free(lock: Any, wait: float) -> bool:
    """Whether ``lock`` can be taken within ``wait`` seconds; when it can,
    it is released again at once."""
    if not lock.acquire(timeout=wait):
        return False
    lock.release()
    return True


class Session:
    """Manages the lifecycle of a single sensor session."""

    def __init__(
        self,
        config: SensorConfig,
        client: ControlPlaneClient,
        event_queue: EventQueue | None = None,
    ) -> None:
        self.config = config
        self.client = client

        # All Session state must be initialised BEFORE the EventQueue
        # so the drain thread (which starts inside EventQueue.__init__)
        # can safely call ``self._apply_directive`` from the moment it
        # is alive. Items only enter the queue after start(), so in
        # practice the drain thread idles in queue.get() until the
        # session is fully wired -- but the order here is the safe
        # invariant.
        self.policy = PolicyCache(
            local_limit=config.limit,
            local_warn_at=config.warn_at,
        )
        # MCP Protection Policy cache. Populated at
        # session preflight from GET /v1/mcp-policies/global +
        # /:flavor; refreshed on policy_update directive arrival.
        # Empty until populate runs; fail-open per Rule 28 unless
        # the agent opted into the local failsafe via
        # init(mcp_block_on_uncertainty=True).
        from flightdeck_sensor.core.mcp_policy import MCPPolicyCache

        self.mcp_policy = MCPPolicyCache(
            mcp_block_on_uncertainty=config.mcp_block_on_uncertainty,
        )

        self._state = SessionState.ACTIVE
        self._tokens_used = 0
        self._token_limit: int | None = None
        self._lock = threading.Lock()
        # Stream guards of this session: those that have sent their request
        # and not yet settled, and the settles their finalizers queued (a
        # finalizer may run under a sensor lock, so it never settles
        # inline). The interceptor base owns the protocol; the session
        # owns the state so nothing outlives or crosses sessions.
        self.open_stream_guards: weakref.WeakSet[Any] = weakref.WeakSet()
        self.open_stream_guards_lock = threading.Lock()
        self.queued_stream_settles: collections.deque[Any] = collections.deque()
        # Calls the provider accepted and has not finished (Gemini's
        # background interactions), by the id their result is read under,
        # oldest first. Read and written only under open_stream_guards_lock:
        # the session's end settles them with the open streams, and a
        # signal's shutdown then checks one lock for both.
        self.pending_interactions: collections.OrderedDict[str, Any] = collections.OrderedDict()

        # Child-session posts a framework wrap handed to a worker thread
        # (see track_child_post); end() waits for them before its own
        # session_end, bounded by PENDING_CHILD_POSTS_WAIT_SECS.
        self._pending_child_posts: set[concurrent.futures.Future[Any]] = set()
        self._pending_child_posts_lock = threading.Lock()

        self._shutdown_requested: bool = False
        self._shutdown_reason: str = ""

        # Ending the session. Whoever acquires _end_claim (never released;
        # acquired without waiting, so a signal handler can try it) ends
        # it: end(), on its caller's thread, or a SIGTERM / SIGINT handler,
        # through the event queue's drain thread (_signal_shutdown).
        # _ended is set once session_end has been sent or has failed, and
        # _ending_thread names the thread end() runs on, so a signal that
        # interrupts that very end() does not wait for it.
        self._end_claim = threading.Lock()
        self._ended = threading.Event()
        self._ending_thread: int | None = None
        self._signal_shutdown: DrainShutdown | None = None
        # The signal handlers start() installed, so release_process_hooks()
        # can take them back out.
        self._signal_handlers: list[tuple[signal.Signals, _SessionSignalHandler]] = []

        # Prefer the already-resolved hostname from config (which
        # honors FLIGHTDECK_HOSTNAME for k8s pod grouping); fall
        # back to socket for tests that construct Session /
        # SensorConfig directly without going through init().
        self._host = config.hostname or socket.gethostname()
        self._framework: str | None = None
        # How many modules were loaded when the framework classifiers
        # last ran for an unknown framework (-1: not yet). An application
        # that imports its framework after init() has none loaded when
        # init() runs them; while the framework is unknown, building an
        # event runs them again when this number has changed (see
        # _detect_late_framework).
        self._framework_scan_modules = -1
        self._model: str | None = None

        # Set by _post_event on the first response envelope where the
        # ingestion API reports attached=true (always the session_start
        # response). Guards the INFO log so it fires exactly
        # once per process even if a future protocol extension sends
        # attached=true on subsequent events.
        self._attached_logged = False

        # Runtime context (hostname, OS, git, orchestration, frameworks
        # ...). Set once via set_context() before start() and attached
        # to the session_start event payload only. The control plane
        # stores it once in sessions.context and never updates it.
        self._context: dict[str, Any] = {}

        # MCP server fingerprints captured during ClientSession.initialize().
        # Append-only list (a session may connect to multiple MCP servers).
        # Merged into ``context.mcp_servers`` on the session_start event
        # payload — see _build_payload. Held under self._lock for the
        # same multi-thread reasons as _tokens_used / _model.
        self._mcp_servers: list[MCPServerFingerprint] = []

        # originating_event_id chain. Tracks the
        # UUID of the most-recent ``post_call`` emission so downstream
        # events (tool_call, llm_error, mcp_*, policy_mcp_*,
        # policy_warn/degrade/block) can stamp
        # ``payload.originating_event_id`` and the dashboard can chain
        # them visually. Only ``_post_call`` sets it, to the post_call's
        # own id, and nothing clears it; ``None`` until the session's
        # first post_call. session_start / session_end /
        # mcp_server_attached do NOT set it because they don't belong
        # to any LLM call.
        self._current_call_event_id: str | None = None

        # Per-(provider, request_id) retry counter for llm_error
        # enrichment. Bounded LRU at 256 entries; eviction-on-overflow
        # keeps memory bounded for long-lived sessions making millions
        # of calls. The field's value is "did the retry chain finally
        # give up" — a short-window question — so older entries don't
        # matter.
        from collections import OrderedDict as _OrderedDict

        self._retry_counters: _OrderedDict[tuple[str, str], int] = _OrderedDict()

        # Lazy import to avoid circular dependency at module level.
        from flightdeck_sensor.transport.client import EventQueue as LocalEventQueue

        # Wire _apply_directive as the directive HANDLER (not the
        # drain-thread callback). EventQueue's two-queue pattern
        # runs the handler on a dedicated
        # ``flightdeck-directive-queue`` daemon thread, so:
        #   * a slow custom handler cannot back up the event queue
        #   * flush() called from inside _apply_directive (e.g. on
        #     shutdown) does not deadlock, because the directive
        #     handler thread is not the drain thread
        # Tests / external callers can still pass an explicit
        # ``event_queue`` to opt out (e.g. unit tests that mock the
        # queue entirely).
        self.event_queue: EventQueue = event_queue or LocalEventQueue(
            client,
            directive_handler=self._apply_directive,
            directive_session_id=config.session_id,
            directive_router=_route_sdk_directive,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Preflight policy, fire SESSION_START, register handlers, and sync directives.

        Policy preflights run before SESSION_START emission so the
        session_start payload's policy_snapshot reflects the actual
        in-effect policy state. Otherwise the snapshot is empty for
        every fresh session — the cache hasn't populated yet.
        """
        self._preflight_policy()
        self._preflight_mcp_policy()
        self._post_event(EventType.SESSION_START)
        self._register_handlers()

        from flightdeck_sensor import _directive_registry

        if _directive_registry:
            self._sync_directives(_directive_registry)

        if not self.config.quiet:
            _log.info(
                "Flightdeck session started: flavor=%s session=%s",
                self.config.agent_flavor,
                self.config.session_id,
            )

    def end(self) -> None:
        """Fire SESSION_END and clean up.

        Safe to call multiple times -- second call is a no-op. When a
        SIGTERM / SIGINT handler has already started ending the session on
        the drain thread, this waits for that to finish (as long as such a
        shutdown can take, SHUTDOWN_LIMIT_SECS from the signal), so a
        process exiting right after the signal -- at exit, or through
        ``teardown()`` -- still sends session_end first.
        """
        if not self._end_claim.acquire(blocking=False):
            shutdown = self._signal_shutdown
            if shutdown is not None:
                shutdown.wait()
            return
        self._ending_thread = threading.get_ident()
        self._state = SessionState.CLOSED
        try:
            # A framework wrap's last child posts, still running in a worker
            # thread, go out before this session's end and before the client
            # closes under them. Inside the try, so an interrupt during the
            # wait still sets _ended.
            self.wait_child_posts(PENDING_CHILD_POSTS_WAIT_SECS)
            # Streams still open on this session settle now and their events
            # are flushed before session_end goes out, so the workers see the
            # post_call on an open session and roll its tokens up; a guard
            # collected later could no longer report at all.
            self._settle_open_streams()
            try:
                self.event_queue.flush()
            except Exception:
                _log.debug("Flushing settled streams at session end failed", exc_info=True)
            self._post_event(EventType.SESSION_END)
        finally:
            self._ended.set()
        self.event_queue.flush()
        self.event_queue.close()
        self.client.close()
        if not self.config.quiet:
            _log.info(
                "Flightdeck session ended: session=%s tokens=%d",
                self.config.session_id,
                self._tokens_used,
            )

    def track_child_post(self, future: concurrent.futures.Future[Any]) -> None:
        """Register a child-session post a framework wrap runs in a worker
        thread, so :meth:`end` waits for it (see :meth:`wait_child_posts`)."""
        with self._pending_child_posts_lock:
            self._pending_child_posts.add(future)
        future.add_done_callback(self._forget_child_post)

    def _forget_child_post(self, future: concurrent.futures.Future[Any]) -> None:
        with self._pending_child_posts_lock:
            self._pending_child_posts.discard(future)

    def wait_child_posts(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for the child-session posts
        registered with :meth:`track_child_post`; True when none is left
        running. Never raises."""
        with self._pending_child_posts_lock:
            pending = set(self._pending_child_posts)
        if not pending:
            return True
        try:
            _, not_done = concurrent.futures.wait(pending, timeout=timeout)
        except Exception:
            _log.debug("waiting for child-session posts failed", exc_info=True)
            return False
        return not not_done

    def raise_if_shutdown(self) -> None:
        """Raise the :class:`DirectiveError` a model call's pre_call raises
        once a shutdown directive has arrived; a framework wrap calls it at
        an agent boundary so a stopped run stops there too."""
        with self._lock:
            shutdown = self._shutdown_requested
            reason = self._shutdown_reason
        if shutdown:
            raise DirectiveError("shutdown", reason)

    def _settle_open_streams(self, lock_wait: float | None = None) -> None:
        """Settle the streams still open on this session, and the calls
        whose result was never read, queuing their post_call events. Never
        raises. With ``lock_wait`` (a signal's shutdown) the stream guards'
        lock is waited for only that long; while it stays held both are
        left unsettled."""
        try:
            _interceptor_base.drain_deferred_settles(self)
            _interceptor_base.settle_open_guards(self, lock_wait=lock_wait)
        except Exception:
            _log.debug("Settling open streams at session end failed", exc_info=True)

    def _end_on_drain_thread(self, deadline: float) -> None:
        """The end of the session for a SIGTERM / SIGINT handler, run by
        the event queue's drain thread by ``deadline`` (a
        ``time.monotonic()`` value), once it has posted the events queued
        before the signal.

        The code the signal interrupted may hold one of the sensor's
        locks, and on Python 3.13 may never release it (see
        SHUTDOWN_LOCK_WAIT_SECS), so nothing here waits for one for more
        than a moment, nor at all past the deadline. The open streams are
        settled, and the events that queues posted, only when every lock
        that takes is free. Then session_end goes out last: its counters
        read under the session's lock if it comes free within the moment
        (and not waited for again once found held), without it otherwise
        (plain attribute reads), and sent in one attempt within the time
        left, or SESSION_END_MIN_POST_SECS once it has run out. A failure
        is reported once the shutdown is over, and the response's
        directive is not acted on: the session has ended.
        """
        from flightdeck_sensor.transport.client import (
            SESSION_END_MIN_POST_SECS,
            shutdown_lock_wait,
        )

        probe_until = time.monotonic() + shutdown_lock_wait(deadline)
        session_lock_free = _lock_comes_free(self._lock, _time_until(probe_until))
        if session_lock_free and self._settle_locks_free(_time_until(probe_until)):
            self._settle_open_streams(lock_wait=shutdown_lock_wait(deadline))
            self.event_queue.post_queued()
        try:
            payload = self._build_payload(
                EventType.SESSION_END,
                lock_wait=shutdown_lock_wait(deadline) if session_lock_free else 0.0,
            )
            self.event_queue.post_now(
                payload,
                timeout=max(deadline - time.monotonic(), SESSION_END_MIN_POST_SECS),
            )
        finally:
            self._ended.set()
        self.client.close()

    def _report_signal_end(self) -> None:
        """Log the end of a session a signal ended; run by the drain thread
        once that shutdown is over, since logging takes locks the code the
        signal interrupted may hold."""
        if not self.config.quiet:
            _log.info(
                "Flightdeck session ended on signal: session=%s tokens=%d",
                self.config.session_id,
                self._tokens_used,
            )

    def _settle_locks_free(self, lock_wait: float) -> bool:
        """Whether the other locks settling a stream takes -- the stream
        guards', the policy cache's and the event queue's -- can be had
        within ``lock_wait`` seconds in all; each is released again at
        once. (The session's is checked first, on its own: see
        :meth:`_end_on_drain_thread`.)"""
        deadline = time.monotonic() + lock_wait
        for lock in (self.open_stream_guards_lock, self.policy._lock):
            if not _lock_comes_free(lock, _time_until(deadline)):
                return False
        return self.event_queue.lock_is_free(_time_until(deadline))

    def settle_locks_free_now(self) -> bool:
        """Whether every lock settling a stream takes is free this moment.
        For a settle in code the garbage collector may be running, inside
        a critical section of the same thread, where waiting would never
        end."""
        return _lock_comes_free(self._lock, 0.0) and self._settle_locks_free(0.0)

    def _counters(self, lock_wait: float | None = None) -> tuple[int, str | None, str | None]:
        """The session's token total, framework and model, read under its
        lock. With ``lock_wait`` (a signal's shutdown) the lock is waited
        for only that long and then read without: three plain attribute
        reads, which at worst miss a call being recorded that moment."""
        if lock_wait is None:
            with self._lock:
                return self._tokens_used, self._framework, self._model
        acquired = self._lock.acquire(timeout=lock_wait)
        try:
            return self._tokens_used, self._framework, self._model
        finally:
            if acquired:
                self._lock.release()

    def set_context(self, context: dict[str, Any]) -> None:
        """Attach runtime context for inclusion in the session_start event.

        Called once from ``init()`` after running the context
        collectors. Set BEFORE :meth:`start` so the first event
        payload carries the context dict.
        """
        self._context = context

    def record_usage(self, usage: TokenUsage) -> int:
        """Atomically increment session token counts and return the new total.

        Returning the post-increment value lets concurrent callers
        capture **their own** contribution without re-reading
        ``self._tokens_used`` after the lock is released, which would
        otherwise let another thread's increment leak into this
        thread's reported ``tokens_used_session``.
        """
        with self._lock:
            self._tokens_used += usage.total
            return self._tokens_used

    def record_model(self, model: str) -> None:
        """Record the model used in the most recent call."""
        with self._lock:
            self._model = model

    # ------------------------------------------------------------------
    # Originating-event-id chain
    # ------------------------------------------------------------------

    def set_current_call_event_id(self, event_id: str | None) -> None:
        """Stash the most-recent post_call emission's UUID so the events
        that follow it (its tool calls, an llm_error filed beside it, the
        MCP and policy events after it) can reference it via
        ``originating_event_id``. Called by the interceptor's _post_call
        with the post_call's own id, just before the post_call is
        enqueued; nothing clears it, so it holds until the next
        post_call replaces it."""
        with self._lock:
            self._current_call_event_id = event_id

    def get_current_call_event_id(self) -> str | None:
        """Read the most-recent post_call's event id, or None before the
        session's first post_call. Called by downstream emissions to
        thread ``payload.originating_event_id`` through."""
        with self._lock:
            return self._current_call_event_id

    def record_retry_attempt(self, provider: str, request_id: str | None) -> int:
        """Increment + return the retry counter for an llm_error.

        Keyed by ``(provider, request_id)`` — the SDK's request_id is
        unique per logical request and preserved across retries by
        every major SDK we wrap. Returns 1 on the first emission for
        a key, 2 on the second, and so on. When ``request_id`` is
        ``None`` (provider didn't surface one) the counter is keyed
        by ``(provider, "")`` and effectively counts unattributed
        errors per-provider.

        Bounded LRU at 256 entries; eviction-on-overflow keeps the
        dict small in long-running sessions.
        """
        key = (provider or "", request_id or "")
        with self._lock:
            current = self._retry_counters.get(key, 0) + 1
            self._retry_counters[key] = current
            self._retry_counters.move_to_end(key)
            while len(self._retry_counters) > _RETRY_COUNTER_LRU_SIZE:
                self._retry_counters.popitem(last=False)
            return current

    def record_framework(self, framework: str) -> None:
        """Record the framework if detected."""
        with self._lock:
            self._framework = framework

    def _detect_late_framework(self) -> None:
        """Pick up a framework the application imported after init().

        Runs the framework classifiers again while the session's
        framework is unknown, and only when more modules are loaded than
        at the last run, so once the label resolves (or while nothing is
        imported) an event costs one attribute read and one ``len``. The
        first label found becomes the session's ``framework``, and the
        versioned entries replace ``context.frameworks`` for the
        sub-agent ``session_start`` events that inherit the context.
        Skipped once the session is ending: a signal's shutdown marks the
        session closed before it wakes the drain thread (and records
        ``_signal_shutdown`` only after), and nothing on that path may
        load a module, which a distribution-metadata lookup can.
        Never raises: attribution is best-effort.
        """
        if (
            self._framework is not None
            or self._state is SessionState.CLOSED
            or self._signal_shutdown is not None
        ):
            return
        try:
            loaded = _runtime_context.module_count()
            if loaded == self._framework_scan_modules:
                return
            self._framework_scan_modules = loaded
            found = _runtime_context.detect_frameworks()
            label = _runtime_context.framework_label(found[0]) if found else None
            if label is None:
                return
            with self._lock:
                if self._framework is not None:
                    return
                self._framework = label
                self._context = {**self._context, "frameworks": found}
        except Exception:
            _log.debug("late framework detection failed", exc_info=True)

    def record_mcp_server(self, fingerprint: MCPServerFingerprint) -> bool:
        """Append an MCP server fingerprint captured at initialize time.

        Called by the MCP interceptor's patched ``ClientSession.initialize``
        once per server handshake. Order of arrival is preserved so the
        dashboard can render servers in the order the agent connected.
        Duplicates (same name + transport) are de-duplicated in case a
        framework reconstructs a session against the same server.

        Returns ``True`` when the fingerprint is a new addition,
        ``False`` when it was de-duplicated. The interceptor uses
        the boolean to gate ``mcp_server_attached`` emission —
        a duplicate initialize must not re-broadcast the attach event
        (idempotency at the source matches the worker's idempotency
        at the sink).
        """
        with self._lock:
            for existing in self._mcp_servers:
                if (
                    existing.name == fingerprint.name
                    and existing.transport == fingerprint.transport
                ):
                    return False
            self._mcp_servers.append(fingerprint)
            return True

    # ------------------------------------------------------------------
    # Sub-agent emission
    # ------------------------------------------------------------------
    #
    # Framework interceptors (CrewAI Agent.execute, LangGraph
    # agent-bearing nodes, AutoGen 0.4 / 0.2 participant message
    # handlers) wrap a child execution and call:
    #
    #     child_id  = uuid.uuid4().hex
    #     agent_id  = session.derive_subagent_id("Researcher")
    #     session.emit_subagent_session_start(
    #         child_session_id=child_id,
    #         child_agent_id=agent_id,
    #         child_agent_name="researcher@host",
    #         agent_role="Researcher",
    #         incoming_message=SubagentMessage(body=task, captured_at=...),
    #     )
    #     try:
    #         result = framework.execute(...)
    #     except Exception as exc:
    #         session.emit_subagent_session_end(
    #             child_session_id=child_id,
    #             child_agent_id=agent_id,
    #             child_agent_name="researcher@host",
    #             agent_role="Researcher",
    #             state="error",
    #             error={"type": type(exc).__name__, "message": str(exc)},
    #         )
    #         raise
    #     else:
    #         session.emit_subagent_session_end(
    #             child_session_id=child_id,
    #             ...,
    #             outgoing_message=SubagentMessage(body=result, captured_at=...),
    #         )
    #
    # The methods POST through the same control-plane client as every
    # other event so back-pressure / unavailability / capture_prompts
    # behaviour is uniform with the rest of the sensor.

    def new_subagent_scope(
        self,
        *,
        child_session_id: str,
        child_agent_id: str,
        child_agent_name: str,
        agent_role: str,
    ) -> SubagentScope:
        """A scope for a child session of this Session, to enter around
        the child's work with :meth:`enter_subagent_scope`."""
        return SubagentScope(
            owner_session_id=self.config.session_id,
            child_session_id=child_session_id,
            child_agent_id=child_agent_id,
            child_agent_name=child_agent_name,
            agent_role=agent_role,
        )

    @staticmethod
    def enter_subagent_scope(scope: SubagentScope | None) -> Token[SubagentScope | None]:
        """Run the current context's work as ``scope``'s child (``None``:
        as the sensor's own session) until :meth:`exit_subagent_scope`
        with the returned token. The events the owning Session builds in
        the meantime stay on the sensor's session; the scope only tells
        which child a model response's tool calls belong to (see
        :meth:`note_reported_tool_call`)."""
        return _ACTIVE_SUBAGENT_SCOPE.set(scope)

    @staticmethod
    def exit_subagent_scope(token: Token[SubagentScope | None]) -> None:
        """Restore the scope that was active before the
        :meth:`enter_subagent_scope` that returned ``token``. A token
        from another context (a framework that ends a step elsewhere than
        it started it) is ignored: that context's scope ends with it."""
        try:
            _ACTIVE_SUBAGENT_SCOPE.reset(token)
        except ValueError:
            _log.debug("sub-agent scope exited in another context", exc_info=True)

    def active_subagent_scope(self) -> SubagentScope | None:
        """The child of this Session whose work runs in the current
        context, if any. A scope another Session opened (one ended by
        teardown before a new init) is not this Session's."""
        scope = _ACTIVE_SUBAGENT_SCOPE.get()
        if scope is None or scope.owner_session_id != self.config.session_id:
            return None
        return scope

    def note_reported_tool_call(self, tool_id: str | None) -> None:
        """Record that a model response reported the tool call
        ``tool_id`` as a ``tool_call`` event in the active child, so the
        wrap that runs the tool does not report it again."""
        scope = self.active_subagent_scope()
        if scope is None or not tool_id:
            return
        with self._lock:
            scope.reported_tool_ids.add(tool_id)

    def tool_call_reported(self, scope: SubagentScope, tool_id: str | None) -> bool:
        """Whether a model response in ``scope``'s child already reported
        the tool call ``tool_id``."""
        if not tool_id:
            return False
        with self._lock:
            return tool_id in scope.reported_tool_ids

    def derive_subagent_id(self, agent_role: str) -> str:
        """Return the deterministic ``agent_id`` for a sub-agent of
        the given role under this Session's identity tuple.

        Convenience wrapper around :func:`derive_agent_id` that
        substitutes this Session's identity 5-tuple and joins
        ``agent_role`` as the conditional 6th input. The framework
        interceptors call this once per child execution so the
        per-role agent rollups in the fleet view stay stable across
        a parent's lifetime.
        """
        return str(
            derive_agent_id(
                agent_type=self.config.agent_type,
                user=self.config.user_name,
                hostname=self.config.hostname,
                client_type=self.config.client_type,
                agent_name=self.config.agent_name,
                agent_role=agent_role,
            )
        )

    def _route_subagent_message(
        self,
        message: SubagentMessage | None,
        direction: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Resolve a sub-agent message into (payload_field, content_envelope)
        by body size.

        ``direction`` is ``"incoming"`` or ``"outgoing"`` — written
        into the content envelope so the dashboard's content-fetch
        consumer can label the body without inferring direction
        from the event_type alone.

        Returns:
            ``(None, None)`` when the message is absent OR
            ``capture_prompts`` is False OR the body exceeds the
            hard cap (with a WARN log on the cap path so operators
            notice).

            ``({body, captured_at}, None)`` for bodies at or below
            the inline threshold. Caller stamps the dict into
            payload's ``incoming_message`` / ``outgoing_message``
            field. ``has_content`` stays False; the body lives in
            ``events.payload`` via BuildEventExtra.

            ``(stub, content_envelope)`` for bodies above the
            inline threshold but at or below the hard cap. Caller
            stamps ``stub`` into the payload field, sets
            ``has_content=True``, and stamps ``content_envelope``
            into ``payload['content']`` so the worker's existing
            InsertEventContent path stores the full body in
            ``event_content``. The dashboard fetches via
            ``GET /v1/events/{id}/content``; the
            ``provider="flightdeck-subagent"`` discriminator picks
            the sub-agent renderer over the LLM PromptViewer.
        """
        if message is None or not self.config.capture_prompts:
            return None, None
        # JSON-encode the body once to size it — the same encoding
        # the worker will see on the wire, so this byte count is
        # the authoritative measure for the inline-vs-overflow
        # decision (rather than ``len(str(body))`` which varies per
        # framework body type).
        try:
            # ``allow_nan=False``: a NaN or an infinity in framework state
            # would be written as ``NaN`` / ``Infinity``, which is not JSON,
            # and ingestion would reject the whole session event.
            encoded = json.dumps(message.body, default=_json_default, allow_nan=False)
        except Exception as exc:
            # A body that still cannot be encoded (a cycle, a raising
            # model_dump, a non-finite float) is dropped; the session
            # events still go out.
            _log.warning(
                "sub-agent %s_message body is not JSON-encodable (%s); dropped",
                direction,
                type(exc).__name__,
            )
            return None, None
        body: Any = json.loads(encoded)
        body_bytes = encoded.encode("utf-8")
        size = len(body_bytes)
        if size > SUBAGENT_HARD_CAP_BYTES:
            _log.warning(
                "sub-agent %s_message body exceeds %d-byte hard cap "
                "(size=%d bytes); dropped — capture "
                "the trailing tail elsewhere if needed",
                direction,
                SUBAGENT_HARD_CAP_BYTES,
                size,
            )
            return None, None
        if size <= SUBAGENT_INLINE_THRESHOLD_BYTES:
            return {
                "body": body,
                "captured_at": message.captured_at,
            }, None
        # Overflow: stub on the payload field, full envelope on
        # content. The PromptContent shape required by the existing
        # InsertEventContent has NOT NULL ``messages`` (default
        # ``[]``) and NOT NULL ``response``; we leave messages
        # empty (sub-agent messages aren't LLM messages) and stuff
        # the body into ``response`` along with the direction
        # discriminator. ``input`` stays None — embedding-only
        # column.
        stub = {
            "has_content": True,
            "content_bytes": size,
            "captured_at": message.captured_at,
        }
        envelope: dict[str, Any] = {
            "provider": SUBAGENT_OVERFLOW_PROVIDER,
            "model": "",
            "system": None,
            "messages": [],
            "tools": None,
            "response": {
                "direction": direction,
                "body": body,
                "captured_at": message.captured_at,
            },
            "input": None,
        }
        return stub, envelope

    def emit_subagent_session_start(
        self,
        *,
        child_session_id: str,
        child_agent_id: str,
        child_agent_name: str,
        agent_role: str,
        incoming_message: SubagentMessage | None = None,
        parent_session_id: str | None = None,
        context_extra: dict[str, Any] | None = None,
    ) -> None:
        """Emit a ``session_start`` event for a child sub-agent.

        Called by the framework interceptors at child-context entry.
        ``parent_session_id`` on the wire is this Session's
        ``session_id``, or the ``parent_session_id`` given: a wrap whose
        sub-agent starts sub-agents of its own (an OpenAI Agents agent
        used as a tool) names the child session it runs under, so the
        grandchild nests under that child. ``context_extra`` adds keys to
        the child's ``context`` (this Session's, inherited) on its
        ``session_start``, such as the framework's conversation id.
        ``child_agent_id`` is what
        :meth:`derive_subagent_id` returns for the same role; the
        caller passes it explicitly so the interceptor controls the
        identity end-to-end (and so tests can assert against a known
        UUID without re-derivation).

        ``incoming_message`` carries the parent's input to the child
        (CrewAI task description, LangGraph inbound state, Claude
        Code Task ``prompt`` argument). Routing depends on body size
        — see :meth:`_route_subagent_message`.
        ``capture_prompts=False`` drops the body at this boundary
        regardless of size.
        """
        payload = self._build_subagent_payload(
            event_type=EventType.SESSION_START,
            child_session_id=child_session_id,
            child_agent_id=child_agent_id,
            child_agent_name=child_agent_name,
            agent_role=agent_role,
            parent_session_id=parent_session_id,
        )
        if context_extra:
            payload["context"] = {**payload.get("context", {}), **context_extra}
        stub_or_inline, content_envelope = self._route_subagent_message(
            incoming_message,
            "incoming",
        )
        if stub_or_inline is not None:
            payload["incoming_message"] = stub_or_inline
        if content_envelope is not None:
            payload["has_content"] = True
            payload["content"] = content_envelope
        self.client.post_event(payload)

    def emit_subagent_session_end(
        self,
        *,
        child_session_id: str,
        child_agent_id: str,
        child_agent_name: str,
        agent_role: str,
        state: str = SUBAGENT_STATE_CLOSED,
        outgoing_message: SubagentMessage | None = None,
        error: dict[str, Any] | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        """Emit a ``session_end`` event for a child sub-agent.

        ``parent_session_id`` is the one the child's ``session_start``
        named (this Session's ``session_id`` when not given).

        ``state`` defaults to ``"closed"`` for the success path; the
        framework interceptors pass ``state="error"`` when the
        child's execution raised, alongside an ``error`` dict
        carrying ``type`` (exception class name) and ``message``
        (exception string; :func:`subagent_error` builds it). The
        message is the exception's text, which can quote a tool's
        arguments or a model's reply, so it is sent only with
        ``capture_prompts`` on; with capture off the block carries the
        type alone. The L8 row-level failure cue on the
        dashboard reads ``state=error`` to render the red dot on
        Investigate / Fleet AgentTable / swimlane left panel.

        ``outgoing_message`` carries the child's response back to
        the parent. Same capture_prompts gating as
        ``incoming_message``.
        """
        payload = self._build_subagent_payload(
            event_type=EventType.SESSION_END,
            child_session_id=child_session_id,
            child_agent_id=child_agent_id,
            child_agent_name=child_agent_name,
            agent_role=agent_role,
            parent_session_id=parent_session_id,
        )
        # Default state="closed" matches the worker's existing
        # session_end → state=closed projection. Only emit the
        # explicit "state" key when the child ended in an error so
        # the wire shape stays unchanged for the success path.
        if state != SUBAGENT_STATE_CLOSED:
            payload["state"] = state
        if error is not None:
            payload["error"] = (
                error
                if self.config.capture_prompts
                else {k: v for k, v in error.items() if k != SUBAGENT_ERROR_MESSAGE_KEY}
            )
        stub_or_inline, content_envelope = self._route_subagent_message(
            outgoing_message,
            "outgoing",
        )
        if stub_or_inline is not None:
            payload["outgoing_message"] = stub_or_inline
        if content_envelope is not None:
            payload["has_content"] = True
            payload["content"] = content_envelope
        self.client.post_event(payload)

    def emit_agent_handoff(
        self,
        *,
        from_agent: str | None,
        to_agent: str | None,
        child_session_id: str | None = None,
        child_agent_id: str | None = None,
        child_agent_name: str | None = None,
        agent_role: str | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        """Report a framework hand-off: one agent passing the conversation
        to another.

        Emits the ``agent_handoff`` ``session_signal`` the OTLP GenAI
        receiver emits for the same fact, so the worker and the dashboard
        store and show a hand-off the same way whichever reported it.
        ``signal_data`` holds ``from`` and ``to``, the agents' names,
        each trimmed, cut to :data:`HANDOFF_AGENT_NAME_MAX_BYTES` at a
        UTF-8 boundary and left out when empty or not a string (a lone
        surrogate in a name becomes ``?``).

        The names are metadata and are sent whatever ``capture_prompts``
        says. What was handed over is content and is never taken here:
        the transfer's tool call and the next model call carry it under
        the capture gate.

        The signal goes on the session of the agent handing off: this
        Session by default, or the child session the wrap names with
        ``child_session_id``, ``child_agent_id``, ``child_agent_name``
        and ``agent_role`` (the identity it passed to
        :meth:`emit_subagent_session_start`, and the
        ``parent_session_id`` it named there, if any). A child identity
        given in part is dropped with a warning rather than sent on the
        wrong session. A directive in the response is applied on the
        sensor's own session and discarded on a child's, as the child
        ``session_start`` and ``session_end`` discard theirs.

        Nothing is sent once the session has ended or is shutting down
        (``end()`` ran, a SIGTERM / SIGINT shutdown started, or a
        shutdown directive arrived).

        Posted synchronously, as the child ``session_start`` and
        ``session_end`` are: a queued signal could reach ingestion after
        the child's ``session_end``, and the worker drops an event that
        arrives for a closed session. The post is one attempt bounded by
        :data:`HANDOFF_POST_TIMEOUT_SECS`, so a slow or unreachable
        control plane holds the agent's hand-off for about that long at
        most; a failure then follows the unavailability policy. Never
        raises, except the :class:`DirectiveError` the ``halt`` policy
        raises when the control plane is unreachable.
        """
        self._post_framework_signal(
            SIGNAL_AGENT_HANDOFF,
            (("from", from_agent), ("to", to_agent)),
            child=(child_session_id, child_agent_id, child_agent_name, agent_role),
            parent_session_id=parent_session_id,
        )

    def emit_guardrail_tripwire(
        self,
        *,
        guardrail: str | None,
        kind: str,
        agent: str | None,
        child_session_id: str | None = None,
        child_agent_id: str | None = None,
        child_agent_name: str | None = None,
        agent_role: str | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        """Report a framework guardrail that fired: an input or output
        guardrail whose tripwire triggered, or a tool guardrail that
        refused a tool call's input or output.

        Emits the ``guardrail_tripwire`` ``session_signal``, whose
        ``signal_data`` holds ``guardrail`` (the guardrail's name),
        ``kind`` (one of :data:`GUARDRAIL_KINDS`) and ``agent`` (the
        agent it guarded). The names are cut and left out as
        :meth:`emit_agent_handoff`'s are; a ``kind`` outside
        :data:`GUARDRAIL_KINDS` is left out. The guardrail's verdict,
        its output info and the text it checked are never read: the
        signal carries names only, whatever ``capture_prompts`` says,
        and no model, tokens or content.

        It goes on the session of the guarded agent, the sensor's own or
        the child the wrap names, and is posted, bounded and skipped
        after the session ends exactly as a hand-off is (see
        :meth:`emit_agent_handoff`). Never raises, except the
        :class:`DirectiveError` the ``halt`` policy raises when the
        control plane is unreachable.
        """
        self._post_framework_signal(
            SIGNAL_GUARDRAIL_TRIPWIRE,
            (
                ("guardrail", guardrail),
                ("kind", kind if kind in GUARDRAIL_KINDS else None),
                ("agent", agent),
            ),
            child=(child_session_id, child_agent_id, child_agent_name, agent_role),
            parent_session_id=parent_session_id,
        )

    def _post_framework_signal(
        self,
        signal: str,
        names: tuple[tuple[str, object], ...],
        *,
        child: tuple[str | None, str | None, str | None, str | None],
        parent_session_id: str | None,
    ) -> None:
        """Post a framework wrap's ``session_signal`` (a hand-off, a
        guardrail) whose ``signal_data`` is the given names, on this
        Session or on the child session ``child`` names (its session id,
        agent id, agent name and role), synchronously, in one attempt
        bounded by :data:`HANDOFF_POST_TIMEOUT_SECS`. Each name is
        labelled by :func:`_handoff_agent_label` and left out when that
        leaves nothing. See :meth:`emit_agent_handoff` for when nothing
        is sent and what a failure does."""
        try:
            if (
                self._state is SessionState.CLOSED
                or self._signal_shutdown is not None
                or self._shutdown_requested
            ):
                return
            child_session_id, child_agent_id, child_agent_name, agent_role = child
            if any(v is not None for v in child) and not all(child):
                _log.warning(
                    "%s names part of a child session's identity; the signal was not reported",
                    signal,
                )
                return
            data: dict[str, Any] = {}
            for key, name in names:
                label = _handoff_agent_label(name)
                if label:
                    data[key] = label
            payload = self._build_payload(
                EventType.SESSION_SIGNAL,
                signal=signal,
                signal_data=data,
                # A signal names no model: the worker would take one as
                # the session's model.
                model=None,
            )
            if child_session_id is not None:
                payload.update(
                    {
                        "session_id": child_session_id,
                        "parent_session_id": parent_session_id or self.config.session_id,
                        "agent_role": agent_role,
                        "agent_id": child_agent_id,
                        "agent_name": child_agent_name,
                        # The child's own running state, as on its
                        # session_start and session_end.
                        "tokens_used_session": 0,
                        "token_limit_session": None,
                    }
                )
            directive, _ = self.client.post_event(
                payload, timeout=HANDOFF_POST_TIMEOUT_SECS, max_attempts=1
            )
            if directive is not None and child_session_id is None:
                self._apply_directive(directive)
        except DirectiveError:
            raise
        except Exception:
            _log.warning("%s was not reported", signal, exc_info=True)

    def _build_subagent_payload(
        self,
        *,
        event_type: EventType,
        child_session_id: str,
        child_agent_id: str,
        child_agent_name: str,
        agent_role: str,
        parent_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Build a child sub-agent ``session_start`` / ``session_end``
        payload.

        Identity fields are overridden to the child's values;
        non-identity fields (``flavor``, ``framework``, ``host``)
        inherit from this Session because a sub-agent shares its
        parent's deployment scope, framework attribution, and
        hostname. ``parent_session_id`` is this Session's
        ``session_id`` unless the caller names another (a grandchild's
        parent child session).

        The payload includes the LLM-baseline null fields so the
        worker's existing ``EventPayload`` projection (which
        unmarshals strict JSON) accepts the shape without changes
        on the way in. Sub-agent-specific fields
        (``parent_session_id``, ``agent_role``,
        ``incoming_message``, ``outgoing_message``, ``state``,
        ``error``) are added by the caller after this returns.
        """
        self._detect_late_framework()
        out: dict[str, Any] = {
            "session_id": child_session_id,
            "parent_session_id": parent_session_id or self.config.session_id,
            "agent_role": agent_role,
            # Identity overridden for the child.
            "agent_id": child_agent_id,
            "agent_name": child_agent_name,
            "agent_type": self.config.agent_type,
            "client_type": self.config.client_type,
            "user": self.config.user_name,
            "hostname": self.config.hostname,
            # Inherited from the parent's deployment.
            "flavor": self.config.agent_flavor,
            "framework": self._framework,
            "host": self._host,
            # Event metadata.
            "event_type": event_type.value,
            "timestamp": datetime.now(UTC).isoformat(),
            # LLM-baseline nulls (kept for wire-shape parity with
            # other non-MCP events; child sessions don't directly
            # carry per-call token data on session_start /
            # session_end).
            "tokens_used_session": 0,
            "token_limit_session": None,
            "model": None,
            "tokens_input": None,
            "tokens_output": None,
            "tokens_total": None,
            "tokens_cache_read": 0,
            "tokens_cache_creation": 0,
            "latency_ms": None,
            "tool_name": None,
            "tool_input": None,
            "tool_result": None,
            "has_content": False,
            "content": None,
        }
        # Match the parent session_start contract: ingestion requires
        # sensor_version on every session_start event. The sub-agent
        # session_start path inherits the same wire requirement; emitting
        # the parent session's sensor_version is correct since the child
        # session is observed by the same sensor build.
        if event_type == EventType.SESSION_START:
            out["sensor_version"] = _sensor_version()
            # The control plane persists the capture posture from the
            # first session_start it sees for a session id and gates
            # every later content sink on that stored value. Without
            # the flag the child row defaults to "not capturing" and
            # the overflow content routed by the caller is dropped
            # server-side even though the parent captures.
            out["capture_prompts"] = self.config.capture_prompts
            # Inherit the parent's runtime context (os, hostname, user,
            # git_branch, frameworks, etc.) so the dashboard's swimlane
            # renders the same os/hostname pills on the sub-agent row
            # as the parent. Sub-agents share their parent's deployment
            # context — they run in the same process, on the same host,
            # under the same user. The context dict is computed once on
            # the parent's session_start emission and cached on the
            # Session.
            if self._context:
                out["context"] = self._context
        return out

    def post_call_event(
        self,
        event_type: EventType,
        usage: TokenUsage,
        model: str,
        latency_ms: int,
        tool_name: str | None = None,
    ) -> Directive | None:
        """Post a call event and return any received directive."""
        session_total = self.record_usage(usage)
        self.record_model(model)
        return self._post_event(
            event_type,
            model=model,
            tokens_input=usage.input_tokens,
            tokens_output=usage.output_tokens,
            tokens_total=usage.total,
            tokens_used_session=session_total,
            latency_ms=latency_ms,
            tool_name=tool_name,
        )

    def post_call_event_async(
        self,
        event_type: EventType,
        usage: TokenUsage,
        model: str,
        latency_ms: int,
        tool_name: str | None = None,
    ) -> None:
        """Enqueue a call event (non-blocking).  Used on the hot path."""
        session_total = self.record_usage(usage)
        self.record_model(model)
        payload = self._build_payload(
            event_type,
            model=model,
            tokens_input=usage.input_tokens,
            tokens_output=usage.output_tokens,
            tokens_total=usage.total,
            tokens_used_session=session_total,
            latency_ms=latency_ms,
            tool_name=tool_name,
        )
        self.event_queue.enqueue(payload)

    def get_status(self) -> StatusResponse:
        """Build a status snapshot of the current session."""
        with self._lock:
            tokens = self._tokens_used
        limit = self._token_limit
        pct: float | None = None
        if limit is not None and limit > 0:
            pct = round((tokens / limit) * 100, 1)
        return StatusResponse(
            session_id=self.config.session_id,
            flavor=self.config.agent_flavor,
            agent_type=self.config.agent_type,
            state=self._state,
            tokens_used=tokens,
            token_limit=limit,
            pct_used=pct,
        )

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def tokens_used(self) -> int:
        with self._lock:
            return self._tokens_used

    @property
    def token_limit(self) -> int | None:
        return self._token_limit

    # ------------------------------------------------------------------
    # Preflight policy
    # ------------------------------------------------------------------

    def _preflight_policy(self) -> None:
        """Fetch effective policy from control plane on session start.

        Populates PolicyCache before the first LLM call. On any failure
        (network error, 404, parse error), logs at debug level and proceeds
        with empty cache. Fail open.
        """
        try:
            url = (
                f"{self.config.api_url}/v1/policy"
                f"?flavor={self.config.agent_flavor}"
                f"&session_id={self.config.session_id}"
            )
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {self.config.token}"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=_PREFLIGHT_TIMEOUT_SECS) as resp:
                data = json.loads(resp.read().decode())
                from flightdeck_sensor.core.schemas import PolicyResponseSchema

                try:
                    parsed = PolicyResponseSchema.model_validate(data)
                except ValidationError:
                    _log.warning("preflight policy validation failed, using empty cache")
                    return

                policy_fields: dict[str, Any] = {}
                if parsed.token_limit is not None:
                    policy_fields["token_limit"] = parsed.token_limit
                if parsed.warn_at_pct is not None:
                    policy_fields["warn_at_pct"] = parsed.warn_at_pct
                if parsed.degrade_at_pct is not None:
                    policy_fields["degrade_at_pct"] = parsed.degrade_at_pct
                if parsed.degrade_to is not None:
                    policy_fields["degrade_to"] = parsed.degrade_to
                if parsed.block_at_pct is not None:
                    policy_fields["block_at_pct"] = parsed.block_at_pct
                # The API surfaces id + scope on the effective-policy
                # response (the ``store.Policy`` JSON tags include
                # them). Pass through
                # so policy_warn / policy_degrade / policy_block emissions
                # can populate the shared policy_decision block.
                if parsed.id is not None:
                    policy_fields["policy_id"] = parsed.id
                if parsed.scope is not None:
                    matched_scope = parsed.scope
                    if parsed.scope_value:
                        matched_scope = f"{parsed.scope}:{parsed.scope_value}"
                    policy_fields["matched_policy_scope"] = matched_scope
                if policy_fields:
                    self.policy.update(policy_fields)
        except Exception:
            _log.debug("preflight policy fetch failed, proceeding with empty cache", exc_info=True)

    def _preflight_mcp_policy(self) -> None:
        """Populate the MCP Protection Policy cache from the control
        plane at session start. Fetches global + flavor policies
        in two HTTP calls (sequential, ~1s each timeout). Failures
        fail-open per Rule 28 — the cache stays empty and per-call
        evaluation falls back on the local-failsafe toggle if set.
        """
        try:
            self.mcp_policy.populate_from_control_plane(
                api_url=self.config.api_url,
                token=self.config.token,
                flavor=self.config.agent_flavor,
            )
        except Exception:
            _log.debug(
                "preflight mcp policy fetch failed, proceeding with empty cache",
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Custom directives
    # ------------------------------------------------------------------

    def _sync_directives(self, registry: dict[str, DirectiveRegistration]) -> None:
        """Sync registered custom directives with the control plane.

        Sends fingerprints to the server. For any the server does not
        recognise, sends the full schema in a follow-up register call.
        Fails open on any error.
        """
        try:
            summaries = [
                {"name": reg.name, "fingerprint": reg.fingerprint} for reg in registry.values()
            ]
            unknown_fps = self.client.sync_directives(self.config.agent_flavor, summaries)
            if unknown_fps:
                unknown_set = set(unknown_fps)
                to_register = [
                    {
                        "name": reg.name,
                        "description": reg.description,
                        "fingerprint": reg.fingerprint,
                        "parameters": [
                            {
                                "name": p.name,
                                "type": p.type,
                                "description": p.description,
                                "options": p.options,
                                "required": p.required,
                                "default": p.default,
                            }
                            for p in reg.parameters
                        ],
                    }
                    for reg in registry.values()
                    if reg.fingerprint in unknown_set
                ]
                if to_register:
                    self.client.register_directives(self.config.agent_flavor, to_register)
        except Exception:
            _log.debug("directive sync failed, proceeding without sync", exc_info=True)

    def _build_directive_context(self) -> DirectiveContext:
        """Build an execution context for a custom directive handler."""
        with self._lock:
            tokens = self._tokens_used
            model = self._model or ""
        return DirectiveContext(
            session_id=self.config.session_id,
            flavor=self.config.agent_flavor,
            tokens_used=tokens,
            model=model,
        )

    def _build_directive_result_event(
        self,
        directive_name: str,
        success: bool,
        result: Any = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Build a directive_result event payload for a custom directive.

        Field names match the worker's ``consumer.EventPayload`` schema
        (``directive_status`` / ``result`` / ``error``) so that
        ``BuildEventExtra`` can persist them into ``events.payload``.
        Previously this method emitted ``directive_success`` /
        ``directive_result`` / ``directive_error``, none of which the
        worker decoded -- causing the success flag, the handler return
        value, and any handler error message to be silently dropped at
        the ingestion boundary.
        """
        payload = self._build_payload(
            EventType.DIRECTIVE_RESULT,
            directive_name=directive_name,
            directive_action="custom",
            directive_status="success" if success else "error",
        )
        if result is not None:
            payload["result"] = result
        if error is not None:
            payload["error"] = error
        return payload

    def _execute_custom_directive(self, directive: Directive) -> None:
        """Execute a custom directive handler by name.

        Looks up the handler in the global registry, verifies the
        fingerprint matches, executes with a 5-second timeout
        (SIGALRM on non-Windows when running on the main thread --
        bypassed on the directive handler daemon thread, where handlers
        run with no timeout),
        and posts a directive_result event. Never raises -- always
        fails open.

        **Parameter validation is shape-only.**
        ``DirectivePayloadSchema`` validates the top-level shape of
        the directive payload (``directive_name: str``,
        ``fingerprint: str``, ``parameters: dict[str, Any]``), but
        the values inside ``parameters`` are passed to the handler
        unchanged via ``handler(ctx, **params)``. The
        ``DirectiveParameter`` schema declared at registration time
        (the ``parameters=[...]`` argument to
        ``@flightdeck_sensor.directive``) is used to compute the
        fingerprint and to render the dashboard form -- it is NOT
        enforced on incoming directive parameters. Handlers must
        validate their own inputs.
        """
        from flightdeck_sensor import _directive_registry
        from flightdeck_sensor.core.schemas import DirectivePayloadSchema

        try:
            parsed_payload = DirectivePayloadSchema.model_validate(directive.payload)
            name = parsed_payload.directive_name
            fingerprint = parsed_payload.fingerprint
            params = parsed_payload.parameters
        except (ValidationError, Exception) as exc:
            _log.warning("[flightdeck] custom directive payload validation failed: %s", exc)
            return

        reg = _directive_registry.get(name)
        if reg is None:
            _log.warning("[flightdeck] custom directive '%s' not found in registry", name)
            payload = self._build_directive_result_event(
                name, success=False, error="handler not found"
            )
            self.event_queue.enqueue(payload)
            return

        if reg.fingerprint != fingerprint:
            _log.warning(
                "[flightdeck] custom directive '%s' fingerprint mismatch (expected %s, got %s)",
                name,
                reg.fingerprint,
                fingerprint,
            )
            payload = self._build_directive_result_event(
                name, success=False, error="fingerprint mismatch"
            )
            self.event_queue.enqueue(payload)
            return

        ctx = self._build_directive_context()

        try:
            result = self._run_handler_with_timeout(reg.handler, ctx, params)
            payload = self._build_directive_result_event(name, success=True, result=result)
            self.event_queue.enqueue(payload)
        except TimeoutError:
            _log.warning("[flightdeck] custom directive '%s' timed out after 5s", name)
            payload = self._build_directive_result_event(name, success=False, error="timeout")
            self.event_queue.enqueue(payload)
        except Exception as exc:
            _log.warning("[flightdeck] custom directive '%s' raised: %s", name, exc)
            payload = self._build_directive_result_event(name, success=False, error=str(exc))
            self.event_queue.enqueue(payload)

    @staticmethod
    def _run_handler_with_timeout(
        handler: Any,
        ctx: DirectiveContext,
        params: dict[str, Any],
    ) -> Any:
        """Run a directive handler with a 5-second timeout.

        Uses SIGALRM on non-Windows platforms. On Windows, runs without
        a timeout (the handler is trusted to return quickly).
        """
        if os.name != "nt" and threading.current_thread() is threading.main_thread():

            def _alarm_handler(signum: int, frame: Any) -> None:
                raise TimeoutError("custom directive handler timed out")

            old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
            signal.alarm(_CUSTOM_DIRECTIVE_HANDLER_TIMEOUT_SECS)
            try:
                result: Any = handler(ctx, **params)
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old_handler)
            return result
        else:
            return handler(ctx, **params)

    # ------------------------------------------------------------------
    # Event posting
    # ------------------------------------------------------------------

    def _post_event(
        self,
        event_type: EventType,
        **extra: Any,
    ) -> Directive | None:
        """Build the full event payload and POST it to the control plane."""
        payload = self._build_payload(event_type, **extra)
        directive, attached = self.client.post_event(payload)
        # The ingestion response's ``attached`` flag only
        # ever surfaces true on the session_start envelope (the
        # synchronous lookup runs exactly once, at session_start
        # arrival). Guarding on _attached_logged keeps the behaviour
        # defensive: if a future ingestion version sets the flag on
        # more envelopes, we still log the confirmation exactly once
        # per sensor process rather than flooding the log at call
        # cadence.
        if attached and not self._attached_logged:
            self._attached_logged = True
            if not self.config.quiet:
                _log.info(
                    "Attached to existing session %s.",
                    self.config.session_id,
                )
        if directive is not None:
            self._apply_directive(directive)
        return directive

    def _build_payload(
        self,
        event_type: EventType,
        *,
        lock_wait: float | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """The event's payload. ``lock_wait`` bounds the wait for the
        session's lock (see :meth:`_counters`); a signal's shutdown passes
        it."""
        if lock_wait is None:
            # Only a signal's shutdown passes lock_wait, and nothing on
            # that path may load a module.
            self._detect_late_framework()
        tokens_used_session, framework, model = self._counters(lock_wait)

        is_mcp = event_type.value.startswith("mcp_")

        # Mint a sensor-side UUID per event so
        # the originating_event_id chain works without round-tripping
        # the worker. Worker's InsertEvent uses this id directly when
        # present, falling back to gen_random_uuid() only for legacy
        # callers. Idempotency: if a sensor retries the same payload
        # after a network blip, the worker's INSERT ... ON CONFLICT
        # (id, occurred_at) DO NOTHING suppresses the duplicate.
        event_id = str(uuid.uuid4())

        # Common identity + session-level state. Every event (LLM-shaped
        # or MCP-shaped) carries these — they describe WHO the event
        # belongs to and the session's running token state, both of
        # which are meaningful regardless of payload semantics.
        payload: dict[str, Any] = {
            "id": event_id,
            "session_id": self.config.session_id,
            "flavor": self.config.agent_flavor,
            "agent_type": self.config.agent_type,
            # Agent identity fields on every event.
            "agent_id": self.config.agent_id,
            "agent_name": self.config.agent_name,
            "client_type": self.config.client_type,
            "user": self.config.user_name,
            "hostname": self.config.hostname,
            "event_type": event_type.value,
            "host": self._host,
            "framework": framework,
            "tokens_used_session": tokens_used_session,
            "token_limit_session": self._token_limit,
            "timestamp": datetime.now(UTC).isoformat(),
        }

        # originating_event_id chain. Stamp the
        # most-recent post_call's event id onto every downstream
        # emission so the dashboard can render the call → sub-event
        # ancestry; nothing is stamped before the session's first
        # post_call. Suppressed for:
        #   - the originators themselves (PRE_CALL, POST_CALL, EMBEDDINGS
        #     — embeddings is its own originator, not chained off an LLM
        #     call);
        #   - call-window-independent events (SESSION_*, MCP_SERVER_*,
        #     DIRECTIVE_RESULT) that don't belong to any LLM call.
        # The set is the "downstream of an LLM call" types.
        chained_event_types = {
            EventType.TOOL_CALL,
            EventType.LLM_ERROR,
            EventType.POLICY_WARN,
            EventType.POLICY_DEGRADE,
            EventType.POLICY_BLOCK,
            EventType.MCP_TOOL_LIST,
            EventType.MCP_TOOL_CALL,
            EventType.MCP_RESOURCE_LIST,
            EventType.MCP_RESOURCE_READ,
            EventType.MCP_PROMPT_LIST,
            EventType.MCP_PROMPT_GET,
            EventType.POLICY_MCP_WARN,
            EventType.POLICY_MCP_BLOCK,
        }
        if event_type in chained_event_types:
            origin_id = self.get_current_call_event_id()
            if origin_id is not None:
                payload["originating_event_id"] = origin_id

        if not is_mcp:
            # LLM-shaped baseline. Fields are nullable for non-LLM event
            # types (e.g. policy_*, directive_result) where they don't
            # apply, but the columns are part of the established wire
            # contract for everything except MCP events, which are split
            # out so they don't carry six perpetually-null
            # LLM fields through every wire trip and Postgres row.
            payload.update(
                {
                    "model": model,
                    "tokens_input": None,
                    "tokens_output": None,
                    "tokens_total": None,
                    # Cache-token breakdown. Default 0 so the worker
                    # always receives a non-null value for the NOT NULL
                    # DEFAULT 0 columns.
                    "tokens_cache_read": 0,
                    "tokens_cache_creation": 0,
                    "latency_ms": None,
                    "tool_name": None,
                    "tool_input": None,
                    "tool_result": None,
                    "has_content": False,
                    "content": None,
                }
            )

        # Attach runtime context only on session_start events. The
        # control plane stores sessions.context once and never updates
        # it on conflict, so sending it on every event would be
        # wasteful network traffic.
        if event_type == EventType.SESSION_START:
            ctx = dict(self._context) if self._context else {}
            with self._lock:
                if self._mcp_servers:
                    # Merge the per-session MCP server fingerprint
                    # list into context. The worker's UpsertSession ON
                    # CONFLICT writes context once and never updates it,
                    # so any MCP servers connected before session_start
                    # land permanently; servers connected later in the
                    # session do NOT update sessions.context (the per-
                    # event server_name on each MCP_* event is the
                    # authoritative real-time signal).
                    ctx["mcp_servers"] = [fp.to_dict() for fp in self._mcp_servers]
            if ctx:
                payload["context"] = ctx
            # Operator-actionable triage
            # enrichment. sensor_version + interceptor_versions answer
            # "did this session run under the buggy build" without
            # requiring a separate log dive. policy_snapshot answers
            # "what budget/MCP rules were in effect at session start"
            # without joining time-windowed policy state.
            payload["sensor_version"] = _sensor_version()
            # Emit the session's capture posture authoritatively at
            # session_start so the server can persist whether this session
            # is capturing prompt content. Sourced directly from the
            # resolved config — the single source of truth for the flag.
            payload["capture_prompts"] = self.config.capture_prompts
            iv = _collect_interceptor_versions()
            if iv:
                payload["interceptor_versions"] = iv
            ps = _build_policy_snapshot(self.policy, self.mcp_policy)
            if ps:
                payload["policy_snapshot"] = ps

        # session_end carries close_reason for
        # the sensor-knowable paths. Worker fills the rest (orphan
        # timeout / sigkill detection) on the session-table-update
        # path because those decisions live worker-side.
        if event_type == EventType.SESSION_END:
            reason = self._sensor_close_reason(lock_wait)
            if reason is not None:
                payload["close_reason"] = reason

        payload.update(extra)
        return payload

    def _sensor_close_reason(self, lock_wait: float | None = None) -> str | None:
        """Return what the sensor knows about why this session ended.

        Sensor-knowable values:
          * ``directive_shutdown`` — _apply_directive(SHUTDOWN) set
            _shutdown_requested before end() fired.
          * ``normal_exit`` — end() fired with no shutdown flag and
            no policy-block wind-down (the common path: caller invoked
            teardown / atexit).

        Worker fills the orphan-detector and SIGKILL paths because
        those decisions live worker-side. policy_block as a
        close_reason fires when BudgetExceededError tore down the
        process before end(); the sensor's atexit handler then runs
        end() with _shutdown_requested still false but the worker's
        post-mortem can attribute it.

        ``lock_wait`` bounds the wait for the session's lock as in
        :meth:`_counters`.
        """
        if lock_wait is None:
            with self._lock:
                requested = self._shutdown_requested
        else:
            acquired = self._lock.acquire(timeout=lock_wait)
            try:
                requested = self._shutdown_requested
            finally:
                if acquired:
                    self._lock.release()
        return "directive_shutdown" if requested else "normal_exit"

    # ------------------------------------------------------------------
    # Directives
    # ------------------------------------------------------------------

    def _apply_directive(self, directive: Directive) -> None:
        """Apply a directive received from the control plane.

        Called from _post_event() on every event POST response. Must never raise
        for WARN, DEGRADE, or POLICY_UPDATE. SHUTDOWN and SHUTDOWN_FLAVOR set
        the _shutdown_requested flag -- the actual raise happens in _pre_call().
        """
        if directive.action == DirectiveAction.WARN:
            _log.warning("[flightdeck] policy warning: %s", directive.reason)
            # Snapshot the counters under the lock, then use the captured
            # values verbatim (same discipline as the DEGRADE branch).
            with self._lock:
                tokens_used = self._tokens_used
                token_limit = self._token_limit
            # The ingestion API rejects every policy_* event that lacks
            # the shared policy_decision block, so a warn directive that
            # arrived without one was answered with HTTP 400 and never
            # reached the dashboard. policy_id / scope come from the
            # policy fetched at session start; when the directive stems
            # from a policy the sensor never fetched (created after the
            # session started) both fall back to "server" so the event
            # still clears the validator and names its origin.
            from flightdeck_sensor.core.types import PolicyDecisionSummary

            warn_pct = self.policy.warn_at_pct
            denom = token_limit if token_limit and token_limit > 0 else 1
            warn_decision = PolicyDecisionSummary(
                policy_id=self.policy.policy_id or "server",
                scope=self.policy.matched_policy_scope or "server",
                decision="warn",
                reason=(
                    f"Token usage {tokens_used}/{token_limit} "
                    f"({(tokens_used * 100) // denom}%) "
                    f"crossed warn threshold ({warn_pct}%, server policy): "
                    f"{directive.reason}"
                ),
            )
            payload = self._build_payload(
                EventType.POLICY_WARN,
                source="server",
                reason=directive.reason,
                threshold_pct=warn_pct,
                tokens_used=tokens_used,
                token_limit=token_limit,
                policy_decision=warn_decision.as_payload_dict(),
            )
            self.event_queue.enqueue(payload)

        elif directive.action == DirectiveAction.DEGRADE:
            degrade_to = directive.payload.get("degrade_to", "")
            # Lock discipline: capture session state into locals
            # under the lock, then use the captured values verbatim for
            # both the policy_degrade payload and the directive_result
            # ack. A concurrent record_model() / record_usage() would
            # update self._model / self._tokens_used after the lock
            # release, but we never re-read self.* after that — the
            # snapshot below is the canonical "what the session was
            # when DEGRADE arrived." Downstream policy.set_degrade_model
            # doesn't depend on current_model so no further reads needed.
            with self._lock:
                current_model = self._model or ""
                tokens_used = self._tokens_used
                token_limit = self._token_limit
            # POLICY_DEGRADE: the user-facing enforcement decision event.
            # Fires ONCE per directive arrival (not per subsequent call) —
            # per-call swaps are visible via post_call.model only. Source
            # is always ``"server"`` because DEGRADE never originates from
            # a local init(limit=...) threshold (local fires WARN
            # only).
            #
            # Shared policy_decision block.
            # Built inline here (not via PolicyDecisionSummary import) to
            # keep this module dependency-light; the dict shape mirrors
            # PolicyDecisionSummary.as_payload_dict() byte-for-byte.
            from flightdeck_sensor.core.types import PolicyDecisionSummary

            degrade_pct = self.policy.degrade_at_pct
            denom = token_limit if token_limit and token_limit > 0 else 1
            degrade_decision = PolicyDecisionSummary(
                policy_id=self.policy.policy_id or "server",
                scope=self.policy.matched_policy_scope or "server",
                decision="degrade",
                reason=(
                    f"Token usage {tokens_used}/{token_limit} "
                    f"({(tokens_used * 100) // denom}%) "
                    f"crossed degrade threshold ({degrade_pct}%, server policy); "
                    f"model swapped {current_model} → {degrade_to}"
                ),
            )
            policy_event = self._build_payload(
                EventType.POLICY_DEGRADE,
                source="server",
                threshold_pct=degrade_pct,
                tokens_used=tokens_used,
                token_limit=token_limit,
                from_model=current_model,
                to_model=degrade_to,
                policy_decision=degrade_decision.as_payload_dict(),
            )
            self.event_queue.enqueue(policy_event)
            # DIRECTIVE_RESULT (acknowledged): the plumbing-level
            # acknowledgement that pairs with every other inbound
            # directive type. Ordered AFTER the POLICY_DEGRADE so the
            # decision event lands on the timeline before the ack.
            ack = self._build_payload(
                EventType.DIRECTIVE_RESULT,
                directive_name="degrade",
                directive_action="degrade",
                directive_status="acknowledged",
            )
            ack["result"] = {
                "message": "model degraded",
                "from_model": current_model,
                "to_model": degrade_to,
            }
            self.event_queue.enqueue(ack)
            self.policy.set_degrade_model(degrade_to)
            _log.info("[flightdeck] model degraded to: %s", degrade_to)

        elif directive.action == DirectiveAction.POLICY_UPDATE:
            allowed = {
                "token_limit",
                "warn_at_pct",
                "degrade_at_pct",
                "degrade_to",
                "block_at_pct",
            }
            fields = {k: v for k, v in directive.payload.items() if k in allowed}
            self.policy.update(fields)
            _log.debug("[flightdeck] policy updated from directive")

        elif directive.action == DirectiveAction.SHUTDOWN:
            _log.warning(
                "[flightdeck] shutdown directive received: %s",
                directive.reason,
            )
            # Acknowledge shutdown before flipping the flag. flush()
            # is safe to call unconditionally because the two-queue
            # design keeps _apply_directive off the drain
            # thread onto a dedicated directive handler thread. The
            # event queue's drain thread is independent and continues
            # to make progress on Queue.join().
            ack = self._build_payload(
                EventType.DIRECTIVE_RESULT,
                directive_name="shutdown",
                directive_action="shutdown",
                directive_status="acknowledged",
            )
            ack["result"] = {
                "message": "agent shutting down",
                "reason": directive.reason or "directive received",
            }
            self.event_queue.enqueue(ack)
            try:
                self.event_queue.flush()
            except Exception as exc:
                _log.warning(
                    "[flightdeck] shutdown: failed to flush acknowledgement event: %s",
                    exc,
                )
            with self._lock:
                self._shutdown_requested = True
                self._shutdown_reason = directive.reason

        elif directive.action == DirectiveAction.SHUTDOWN_FLAVOR:
            _log.warning(
                "[flightdeck] fleet shutdown directive received for flavor %s: %s",
                self.config.agent_flavor,
                directive.reason,
            )
            # Same architecture as the SHUTDOWN branch above -- safe
            # synchronous flush via the two-queue design.
            ack = self._build_payload(
                EventType.DIRECTIVE_RESULT,
                directive_name="shutdown_flavor",
                directive_action="shutdown_flavor",
                directive_status="acknowledged",
            )
            ack["result"] = {
                "message": "agent shutting down (fleet-wide)",
                "reason": directive.reason or "fleet directive received",
            }
            self.event_queue.enqueue(ack)
            try:
                self.event_queue.flush()
            except Exception as exc:
                _log.warning(
                    "[flightdeck] shutdown_flavor: failed to flush acknowledgement event: %s",
                    exc,
                )
            with self._lock:
                self._shutdown_requested = True
                self._shutdown_reason = directive.reason

        elif directive.action == DirectiveAction.THROTTLE:
            _log.warning(
                "[flightdeck] directive action not yet implemented: throttle. Ignoring.",
            )

        elif directive.action == DirectiveAction.CHECKPOINT:
            _log.warning(
                "[flightdeck] directive action not yet implemented: checkpoint. Ignoring.",
            )

        elif directive.action == DirectiveAction.CUSTOM:
            self._execute_custom_directive(directive)

        else:
            _log.debug("[flightdeck] unknown directive action: %s", directive.action.value)

    # ------------------------------------------------------------------
    # Process exit handlers
    # ------------------------------------------------------------------

    def _register_handlers(self) -> None:
        """Register atexit and signal handlers for clean shutdown."""
        atexit.register(self.end)
        # Only register signal handlers on the main thread
        if threading.current_thread() is threading.main_thread():
            self._register_signal(signal.SIGTERM)
            if os.name != "nt":
                self._register_signal(signal.SIGINT)

    def _register_signal(self, sig: signal.Signals) -> None:
        """Install a handler for ``sig`` that ends the session and then
        passes the signal on to the handler it replaces.

        An ignored signal is left ignored (the application asked for the
        process to carry on, so the session carries on too), and so is a
        handler installed outside Python, which Python cannot pass a
        signal on to.
        """
        prev: Any = signal.getsignal(sig)
        # A handler an ended session left installed (its teardown() ran
        # off the main thread, where it could not be put back) only
        # passes signals on: skip it, so the chain does not grow.
        while isinstance(prev, _SessionSignalHandler) and prev.session is None:
            prev = prev.previous
        if prev is None or prev == signal.SIG_IGN:
            return
        handler = _SessionSignalHandler(self, prev)
        signal.signal(sig, handler)
        self._signal_handlers.append((sig, handler))

    def release_process_hooks(self) -> None:
        """Undo what start() registered with the process, once the session
        has ended; ``teardown()`` calls it, so a process that starts and
        ends sessions in turn does not collect them.

        The atexit callback is unregistered. Each signal handler lets go
        of the session, and on the main thread, when it is still the
        handler installed, the handler it replaced is put back. A handler
        the application or another library installed since stays where
        it is, with this session's handler under it, which from now on
        passes every signal straight on; off the main thread, where a
        handler cannot be changed, this session's handler stays installed
        the same way and the next session's skips it.
        """
        atexit.unregister(self.end)
        on_main_thread = threading.current_thread() is threading.main_thread()
        for sig, handler in self._signal_handlers:
            handler.session = None
            previous = handler.previous
            if on_main_thread and signal.getsignal(sig) is handler:
                signal.signal(sig, previous)
        self._signal_handlers.clear()

    def _on_signal(self, signum: int, frame: Any, prev: Any) -> None:
        """End the session for a SIGTERM / SIGINT, then pass the signal on.

        Python runs this on the main thread, on top of whatever the
        signal interrupted -- possibly inside the session's, the policy's
        or the event queue's lock, none of them re-entrant. So nothing here
        takes or waits for a lock: the shutdown runs on the event queue's
        drain thread and this handler polls for it, for up to
        ``_SIGNAL_SHUTDOWN_WAIT_SECS``, before passing the signal on to the
        handler it replaced. When that handler is the default action,
        which would end the process at once, and session_end is not out
        yet (an event's POST was under way, or the control plane is slow),
        the handler returns instead, and the drain thread delivers the
        signal again once session_end is out, within SHUTDOWN_LIMIT_SECS,
        and goes on delivering it while the handler installed now stays
        installed: one that lands just as the main thread enters a
        blocking call is acted on only when the call returns, and the
        next one interrupts the call.

        A second signal, while that shutdown runs or after it, is passed
        on at once, so it forces the exit. A signal that interrupts end()
        itself (at exit, or ``teardown()``) is passed on at once too; one
        that arrives while end() runs on another thread waits for it.
        """
        if self._signal_shutdown is not None:
            _pass_signal_on(signum, frame, prev)
            return
        if not self._end_claim.acquire(blocking=False):
            ending = self._ending_thread
            if ending is not None and ending != threading.get_ident():
                _wait_until(self._ended.is_set, _SIGNAL_SHUTDOWN_WAIT_SECS)
            _pass_signal_on(signum, frame, prev)
            return
        self._state = SessionState.CLOSED
        shutdown = self.event_queue.shutdown_on_drain_thread(
            self._end_on_drain_thread, self._report_signal_end
        )
        if shutdown is None:
            # No drain thread to send session_end; the worker closes the
            # session once it stops hearing from it.
            _pass_signal_on(signum, frame, prev)
            return
        self._signal_shutdown = shutdown
        if shutdown.wait(_SIGNAL_SHUTDOWN_WAIT_SECS) or prev != signal.SIG_DFL:
            _pass_signal_on(signum, frame, prev)
            return
        if shutdown.redeliver_when_finished(signum, signal.getsignal(signum)):
            _pass_signal_on(signum, frame, prev)
