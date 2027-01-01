"""Claude Agent SDK interceptor.

The Python Claude Agent SDK runs the Claude Code CLI as a subprocess
that calls the model itself, so no provider patch sees its calls. This
interceptor wraps the SDK's internal ``InternalClient.process_query``
(the path every ``query()`` call takes, however the caller imported
``query``) and ``ClaudeSDKClient``, and reports each run from the
SDK's message stream (ARCHITECTURE.md, Sensor > Claude Agent SDK):

* each ``query()`` call, and each ``ClaudeSDKClient`` connection, is one
  run, reported as a session whose id is the Claude Code session id the
  ``init`` message reports, under a ``claude_agent_sdk`` agent; a run that
  resumes a session has its id, and re-opens it;
* ``init`` -> ``session_start``; each assistant message (by message id)
  -> ``post_call``, its tokens settled at the turn's result, with one
  more per model for the calls the stream does not show; each
  ``tool_use`` block -> one ``tool_call`` (an ``mcp_tool_call`` for an
  MCP tool) once its result is read; a refused call -> a
  ``permission_denied`` signal; a compaction -> ``context_compacted``;
  a turn's result -> ``turn_ended``, after an ``llm_error`` when a failed
  model call ended the turn; the end of the run (the ``query()`` stream,
  or the client's disconnect) -> ``session_end``;
* ``PreToolUse`` and ``UserPromptSubmit`` callbacks, added after the
  caller's hooks, apply the run's directives (stop, warn, advisory
  degrade) and the MCP Protection Policy; ``PostToolUse`` and
  ``PostToolUseFailure`` callbacks give a tool's time and say that it
  ran and failed.

It adds ``FLIGHTDECK_SDK_OBSERVED=1`` to the CLI's environment so a
Claude Code plugin the CLI loads does nothing for the run, and never
replaces the caller's hooks or ``can_use_tool``.

Failure-mode posture is fail-open (sensor rule 28): an error while
reporting or in a callback is logged, never reaches the caller's
iteration, and allows the tool call.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from flightdeck_sensor.core.agent_id import derive_agent_id
from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.core.context import framework_label
from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.core.session import _sensor_version
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.core.types import MCPServerFingerprint
from flightdeck_sensor.interceptor import claude_agent_sdk_turn as turn
from flightdeck_sensor.interceptor import claude_agent_sdk_usage as usage
from flightdeck_sensor.interceptor.mcp_identity import expanded, shown_form
from flightdeck_sensor.interceptor.platform import (
    PLATFORM_ANTHROPIC,
    PLATFORM_INVALID_HOST,
    PLATFORM_LOCALHOST,
    is_loopback_host,
    platform_for_host,
)
from flightdeck_sensor.interceptor.tool_credentials import (
    Credentials,
    credentials_to_keep,
    earlier_ones_taken_out_of,
    given_to_connect,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Mapping

    from flightdeck_sensor.core.session import Session
    from flightdeck_sensor.interceptor.mcp_identity import Kind

_log = logging.getLogger("flightdeck_sensor.interceptor.claude_agent_sdk")

_PATCHED_SENTINEL = "_flightdeck_patched"

CLIENT_TYPE = "claude_agent_sdk"
# The per-event ``framework`` label of a run: the framework classifier's
# label for the SDK (core/context.py).
FRAMEWORK = "claude_agent_sdk"
# Set in the CLI's environment so the Claude Code plugin reports nothing
# for a run this interceptor reports.
SDK_OBSERVED_ENV = "FLIGHTDECK_SDK_OBSERVED"

# The API key source an ``init`` message reports when the CLI holds no
# API key: a Claude login, a bearer token or a cloud provider.
_NO_API_KEY_SOURCE = "none"
# Environment variables that point the CLI at a cloud provider, which
# bills per token, with the platform label each one means.
_CLOUD_ENV_VARS = (
    ("CLAUDE_CODE_USE_BEDROCK", "bedrock"),
    ("CLAUDE_CODE_USE_VERTEX", "vertex"),
    ("CLAUDE_CODE_USE_FOUNDRY", "foundry"),
)
_BILLING_MODES = frozenset({"metered", "subscription", "local"})

# How long a run may go without sending anything before its PreToolUse
# callback polls for a directive. The Claude Code plugin's gate uses the
# same 5 s: a stop lands within one tool call of being issued, and a
# busy run, whose events already carry directives, never polls.
_POLL_IDLE_SECS = 5.0
_STOP_ACTIONS = frozenset({"shutdown", "shutdown_flavor"})
_BUDGET_EXCEEDED = "token_budget_exceeded"
_WARN_NOTICE = "Flightdeck: this run crossed its token budget's warning threshold."
# Characters Claude Code replaces with "_" in an MCP server's name when
# it builds the server's tool names (mcp__<server>__<tool>).
_TOOL_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
_MCP_TOOL_PREFIX = "mcp__"
# Bound on an MCP server name taken from a hook's input, as the Claude
# Code plugin bounds it: longer than any real server key.
_MAX_MCP_NAME_CHARS = 256
# How far up from the working directory a project .mcp.json is looked
# for, as the plugin does: deeper than any real checkout.
_MCP_JSON_WALK_LIMIT = 32
# Claude Code sets this for its hooks and its servers, not for itself, so a
# reference to it in a server's definition finds it unset.
_UNSET_IN_DEFINITIONS = "CLAUDE_PROJECT_DIR"
# The credential variables Claude Code documents as empty in a server's URL,
# whatever they hold and whatever default the reference has. The Claude Code
# plugin has the same list (plugin/hooks/scripts/claude_code/mcp.mjs).
_EMPTY_IN_URLS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "HTTPS_PROXY",
    "NPM_TOKEN",
)

# The SDK's cap on one line of the CLI's output while the PostToolUse
# callback is registered. A PostToolUse request repeats the tool's input
# and its structured output on one line, and the SDK ends the run at a
# line over its 1 MiB default. Nothing documents an upper bound on a
# tool's output, so this is 256 times the default, far above what a tool
# returns in practice, and still finite, so a CLI writing one endless
# line cannot take all memory. It is a ceiling, not an allocation.
_STDOUT_LINE_CAP_BYTES = 256 * 1024 * 1024
# Bound on tool_use_id, the fields of mcp_server and every string of
# signal_data: ingestion refuses an event with a longer one, and counts
# bytes.
_MAX_FIELD_BYTES = 256
# Bound on a tool's or a server's name on its event, as the plugin's.
_MAX_NAME_CHARS = 256
# Bound on a failed tool's error text, which is stored inline on the
# event: the plugin's.
_MAX_ERROR_CHARS = 1000
_NO_ERROR_DETAIL = "tool failed (the Claude Agent SDK reported no error detail)"
# The CLI's flags that continue an earlier session, which an application
# can pass through the options' extra_args.
_RESUME_FLAGS = frozenset({"resume", "continue", "r", "c", "from-pr"})
# Fields of a message's usage that change the call's price.
_PRICE_FIELDS = ("service_tier", "speed", "inference_geo")
# provider_metadata.query_source of an event for calls the SDK's stream
# did not show.
_UNLISTED = "unlisted"
# The tool that starts a sub-agent, by its current and its former name.
_AGENT_TOOLS = frozenset({"Agent", "Task"})
# What the SDK's transport sets CLAUDE_CODE_ENTRYPOINT to unless the
# options' env overrides it.
_ENTRYPOINT_ENV = "CLAUDE_CODE_ENTRYPOINT"
_DEFAULT_ENTRYPOINT = "sdk-py"
# Bound on context.entrypoint; a longer value is dropped, not cut, by
# every client that sends one.
_MAX_ENTRYPOINT_BYTES = 64
# How far apart two events of a run are dated at least, when one follows
# from the other at once: a tool after the call that asked for it, a turn's
# end after its last call. With the same date they would list in any order,
# and SQLite keeps milliseconds.
_DATE_STEP = timedelta(milliseconds=1)


def _now() -> datetime:
    return datetime.now(UTC)


def _ticks() -> float:
    """The monotonic clock that durations are measured on."""
    return time.monotonic()


def _flatten(name: str) -> str:
    return _TOOL_NAME_UNSAFE.sub("_", name)


def _longest_prefix(names: Iterable[str], rest: str) -> str | None:
    """The name whose tool-name form is the longest prefix of ``rest``, an
    MCP tool's name after ``mcp__``."""
    matches = (
        n for n in names if rest.startswith(f"{_flatten(n)}__") and len(rest) > len(_flatten(n)) + 2
    )
    return max(matches, key=lambda n: len(_flatten(n)), default=None)


def _cut_bytes(text: str) -> str:
    """``text`` within the server's 256-byte bound, cut at a character
    boundary; a lone surrogate becomes "?"."""
    return text.encode("utf-8", "replace")[:_MAX_FIELD_BYTES].decode("utf-8", "ignore")


def _result_text(output: Any) -> str:
    """The text of a tool result: a string, or its text blocks joined."""
    if isinstance(output, str):
        return output
    if not isinstance(output, list):
        return ""
    texts = (b.get("text") for b in output if isinstance(b, dict) and b.get("type") == "text")
    return "\n".join(t for t in texts if isinstance(t, str))


def _hook_mcp_server(data: dict[str, Any]) -> dict[str, Any] | None:
    """The hook input's ``mcp_server`` as Claude Code sent it, when
    ingestion accepts it: a name and a string or null source, each within
    the bound."""
    hint = data.get("mcp_server")
    if not isinstance(hint, dict):
        return None

    def fits(value: Any) -> bool:
        return isinstance(value, str) and len(value.encode("utf-8", "replace")) <= _MAX_FIELD_BYTES

    name, source = hint.get("name"), hint.get("source")
    if not name or not fits(name) or not (source is None or fits(source)):
        return None
    return {k: hint[k] for k in ("name", "source") if k in hint}


@dataclasses.dataclass
class _Tool:
    """What the callbacks and the stream have said of one tool call, kept
    until its event is sent."""

    # The Claude Code session a callback named.
    session: str | None = None
    # Monotonic time of the PreToolUse callback; None when it never fired.
    started: float | None = None
    # Monotonic time of the PostToolUse or PostToolUseFailure callback.
    ended: float | None = None
    # When the result arrived; None until it does.
    at: datetime | None = None
    # The result as the model received it, kept only under capture.
    output: Any = None
    is_error: bool = False
    # PostToolUseFailure fired: the tool ran and failed.
    failed: bool = False
    # Claude Code named the call as refused, or Flightdeck denied it.
    refused: bool = False
    duration_ms: int | None = None
    interrupted: bool | None = None
    error_text: str | None = None
    mcp_server: dict[str, Any] | None = None
    cwd: str | None = None


@dataclasses.dataclass(frozen=True)
class _Call:
    """A ``post_call`` that was sent."""

    event_id: str
    model: str | None
    at: datetime


def _configured_mcp_servers(cwd: str) -> dict[str, Any]:
    """The MCP servers Claude Code's own config declares for ``cwd``,
    read the way the Claude Code plugin reads them: the nearest
    ``.mcp.json`` up from ``cwd``, then ``~/.claude.json``'s user-wide
    and per-project ``mcpServers``. The first declaration of a name
    wins; an unreadable file contributes nothing."""
    servers: dict[str, Any] = {}

    def add(block: Any) -> None:
        if isinstance(block, dict):
            for name, spec in block.items():
                servers.setdefault(str(name), spec)

    def read(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    directory = Path(cwd)
    for _ in range(_MCP_JSON_WALK_LIMIT):
        found = read(directory / ".mcp.json")
        if isinstance(found, dict):
            add(found.get("mcpServers"))
            break
        if directory.parent == directory:
            break
        directory = directory.parent
    user = read(Path.home() / ".claude.json")
    if isinstance(user, dict):
        add(user.get("mcpServers"))
        projects = user.get("projects")
        if isinstance(projects, dict) and isinstance(projects.get(cwd), dict):
            add(projects[cwd].get("mcpServers"))
    return servers


def _stop_message(reason: str) -> str:
    why = (
        "this run reached its token budget"
        if reason == _BUDGET_EXCEEDED
        else "an operator stopped this run"
    )
    return f"Stopped by Flightdeck: {why}."


def _degrade_notice(degrade_to: Any) -> str:
    to = f" ({degrade_to})" if isinstance(degrade_to, str) and degrade_to else ""
    return (
        "Flightdeck: this run crossed its token budget's degrade threshold. "
        f"A hook cannot change the run's model; use a smaller one{to} to make "
        "the budget last."
    )


# The runs being reported, by Flightdeck session id, so a directive the
# event queue receives for one reaches it.
_runs: dict[str, SdkRun] = {}
_runs_lock = threading.Lock()


def route_directive(session_id: str, directive: Any) -> bool:
    """Apply ``directive`` to the run reported as ``session_id``;
    False when no such run is in progress."""
    with _runs_lock:
        run = _runs.get(session_id)
    if run is None:
        return False
    run.apply_directive(directive)
    return True


# What failed, in the line of a call whose report was lost.
_REPORT_A_CALL = "report a Claude Agent SDK call"

# The model Claude Code names on an assistant message it wrote itself
# (an API error or an interrupt) rather than one the model returned.
_SYNTHETIC_MODEL = "<synthetic>"

# ----------------------------------------------------------------------
# Lazy SDK import, so ``import flightdeck_sensor`` does not load the SDK.
# ----------------------------------------------------------------------

_sdk: Any = None
_internal_client: Any = None
_SDK_AVAILABLE: bool | None = None


def _ensure_imported() -> bool:
    global _sdk, _internal_client, _SDK_AVAILABLE
    if _SDK_AVAILABLE is not None:
        return _SDK_AVAILABLE
    try:
        import claude_agent_sdk
    except ImportError:
        _sdk = None
        _SDK_AVAILABLE = False
        return False
    _sdk = claude_agent_sdk
    _SDK_AVAILABLE = True
    # Private SDK API: when a release moves it, ``query()`` runs go
    # unobserved (with a warning at patch time) while ``ClaudeSDKClient``
    # is still reported.
    try:
        from claude_agent_sdk._internal.client import InternalClient
    except ImportError:
        _internal_client = None
    else:
        _internal_client = InternalClient
    return True


def _current_session() -> Session | None:
    import flightdeck_sensor

    return flightdeck_sensor._session


def observed_options(options: Any) -> Any:
    """``options`` with ``FLIGHTDECK_SDK_OBSERVED=1`` in its ``env``,
    the caller's own entries kept; a new ``ClaudeAgentOptions`` when
    ``options`` is None. Never mutates the caller's object."""
    if options is None:
        return _sdk.ClaudeAgentOptions(env={SDK_OBSERVED_ENV: "1"})
    env = dict(getattr(options, "env", None) or {})
    env[SDK_OBSERVED_ENV] = "1"
    return dataclasses.replace(options, env=env)


def _block_dict(block: Any) -> dict[str, Any]:
    """A content block as the Anthropic API spells it."""
    name = type(block).__name__
    kind = {
        "TextBlock": "text",
        "ThinkingBlock": "thinking",
        "ToolUseBlock": "tool_use",
        "ToolResultBlock": "tool_result",
        "ServerToolUseBlock": "server_tool_use",
        "ServerToolResultBlock": "server_tool_result",
    }.get(name, name)
    try:
        fields = dataclasses.asdict(block)
    except TypeError:
        fields = {}
    return {"type": kind, **fields}


def _token_fields(counts: usage.Counts, output: int, *, one_hour_stated: bool) -> dict[str, Any]:
    """Token fields of a post_call: input counts the cache reads and
    writes, as the sensor's Anthropic provider does."""
    tokens_input = counts.uncached + counts.cache_read + counts.cache_write
    fields: dict[str, Any] = {
        "tokens_input": tokens_input,
        "tokens_output": output,
        "tokens_total": tokens_input + output,
        "tokens_cache_read": counts.cache_read,
        "tokens_cache_creation": counts.cache_write,
    }
    if one_hour_stated:
        fields["tokens_cache_creation_1h"] = counts.cache_write_1h
    return fields


def _resumes(options: Any) -> bool:
    """Whether the run continues an earlier session, whose totals its
    results then include."""
    extra = getattr(options, "extra_args", None) or {}
    return bool(
        getattr(options, "resume", None)
        or getattr(options, "continue_conversation", False)
        or any(str(flag).partition("=")[0] in _RESUME_FLAGS for flag in list(extra))
    )


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


def run_env(options: Any) -> dict[str, str]:
    """The environment the CLI runs with: the process's, overlaid by
    the options' ``env`` (the SDK merges them the same way)."""
    env = dict(os.environ)
    extra = getattr(options, "env", None)
    if isinstance(extra, dict):
        env.update({str(k): str(v) for k, v in dict_copy(extra).items()})
    return env


def _platform(env: Mapping[str, str]) -> tuple[str, bool]:
    """The platform the CLI calls, and whether it is a cloud provider."""
    for name, label in _CLOUD_ENV_VARS:
        if _truthy(env.get(name)):
            return label, True
    base_url = (env.get("ANTHROPIC_BASE_URL") or "").strip()
    if not base_url:
        return PLATFORM_ANTHROPIC, False
    try:
        host = (urlsplit(base_url).hostname or "").rstrip(".")
    except ValueError:
        return PLATFORM_INVALID_HOST, False
    if is_loopback_host(host):
        return PLATFORM_LOCALHOST, False
    return platform_for_host(host), False


def billing_mode(env: Mapping[str, str], api_key_source: Any) -> str:
    """The run's billing mode, by the plugin's precedence: an explicit
    ``FLIGHTDECK_BILLING_MODE``; metered on a cloud provider or with a
    bearer token (``ANTHROPIC_AUTH_TOKEN``); a subscription when the CLI
    holds no API key (a Claude login); metered otherwise."""
    override = (env.get("FLIGHTDECK_BILLING_MODE") or "").strip().lower()
    if override in _BILLING_MODES:
        return override
    if _platform(env)[1] or (env.get("ANTHROPIC_AUTH_TOKEN") or "").strip():
        return "metered"
    return "subscription" if api_key_source == _NO_API_KEY_SOURCE else "metered"


class SdkRun:
    """The Flightdeck session of one SDK run, fed the run's messages.

    The session ends when the run does: the ``query()`` stream is
    exhausted or closed, or the client disconnects. A ``ResultMessage``
    ends one turn only; a run can have several.
    """

    def __init__(
        self,
        session: Session,
        *,
        env: Mapping[str, str],
        mcp_servers: Any = None,
        entrypoint: str | None = None,
        resumed: bool = False,
    ) -> None:
        self._session = session
        self._env = env
        self._entrypoint = entrypoint
        self._platform = _platform(env)[0]
        # The options' MCP servers by name; a file path (not a dict)
        # leaves this empty, and the CLI's config files are read instead.
        self._mcp_servers: dict[str, Any] = (
            {str(k): v for k, v in dict_copy(mcp_servers).items()}
            if isinstance(mcp_servers, dict)
            else {}
        )
        # What the options connect those servers with, taken out of what is
        # captured from now on: a server can quote it in an error or an answer.
        self._given: list[Credentials] = []
        self._captures = session.config.capture_prompts
        if self._captures:
            try:
                self._given = _given_to_servers(self._mcp_servers, env)
            except Exception as exc:
                log_fault(
                    _log,
                    "note what the options give the MCP servers of a run, which a later call's "
                    "content can hold; the run is reported without its content",
                    exc,
                )
                self._captures = False
        # Claude Code's config files, read once per working directory:
        # ~/.claude.json can be large, and a hook callback runs on the
        # SDK's event loop.
        self._configured: dict[str, dict[str, Any]] = {}
        # Guards what the event queue's drain thread and the SDK's event
        # loop share: the control state, written by the one and read by
        # the other's hook callbacks, and the latest date, set by both.
        self._lock = threading.Lock()
        self._stopped: str | None = None
        self._notices: list[str] = []
        # The main loop's model, and the one its next call is to use.
        self._model: str | None = None
        self._model_asked: str | None = None
        self._last_request = time.monotonic()
        cfg = session.config
        self._agent_id = str(
            derive_agent_id(
                agent_type=cfg.agent_type,
                user=cfg.user_name,
                hostname=cfg.hostname,
                client_type=CLIENT_TYPE,
                agent_name=cfg.agent_name,
            )
        )
        self.session_id: str | None = None
        self._ended = False
        self._billing_mode = "metered"
        # The bare label on every event; the versioned entry leads the
        # session_start's context.frameworks.
        self._framework = FRAMEWORK
        version = getattr(_sdk, "__version__", None)
        self._framework_entry = (
            f"{FRAMEWORK}/{version}" if isinstance(version, str) and version else FRAMEWORK
        )
        self._prompt: str | None = None
        self._tokens_used = 0
        self._ledger = usage.UsageLedger(resumed=resumed)
        # With partial messages: the message each chain is streaming, and
        # the usage each message ended with.
        self._streaming: dict[str | None, Any] = {}
        self._final_usage: dict[Any, Any] = {}
        self._last_result: Any = None
        # The assistant message being collected in each chain: the run's
        # own (key None) and each sub-agent's (its parent_tool_use_id).
        # A message is streamed as one AssistantMessage per content block
        # under one message id, and chains can interleave, so a message
        # is complete when its chain moves to another message id, at a
        # result, or at the end. A tool result does not complete it: the
        # CLI runs tools while the message is still streaming, so a
        # result can arrive between two of its blocks.
        self._pending: dict[str | None, dict[str, Any]] = {}
        # The latest date an event of the run carries.
        self._latest: datetime | None = None
        # When the model last sent a block, in any chain.
        self._last_block: datetime | None = None
        # Message ids already reported, so a message is counted once, with
        # the call each became (None for Claude Code's own messages).
        self._reported: dict[str, _Call | None] = {}
        # Tool calls by tool_use_id. All of it is written on the SDK's
        # event loop, by the stream and by the hook callbacks, which can
        # run ahead of an application that reads the stream slowly.
        self._tools: dict[str, _Tool] = {}
        # tool_use blocks whose post_call was sent and whose own event
        # was not, with that call.
        self._waiting: dict[str, tuple[dict[str, Any], _Call]] = {}
        self._sent_tools: set[str] = set()
        # Refused calls that owe no further permission_denied signal: it
        # was sent, or Flightdeck denied the call itself.
        self._denials: set[str] = set()
        # When each sub-agent's tool call started (monotonic): the start
        # of the sub-agent's first model call.
        self._agent_started: dict[str, float] = {}
        # When each chain's next model call had what it needed (monotonic):
        # its tools' results, or for the main loop the prompt. None once a
        # message took it; no entry before a chain's first message.
        self._ready: dict[str | None, float | None] = {}
        # The UserPromptSubmit callback's time, until the turn's init
        # message is read: an application that reads the stream slowly can
        # still be reading the turn before.
        self._prompted: float | None = None
        # The ``error`` value of the main loop's last message, when that is
        # Claude Code's own report of an API error.
        self._api_error: str | None = None
        # Refused calls an earlier result of the run listed.
        self._listed_denials: set[str] = set()
        # From the init message.
        self._server_names: list[str] = []
        self._cwd: str | None = None
        # A client's message can come through receive_messages() and
        # receive_response(); the second sight of it is skipped.
        self._last_message: Any = None

    # -- feeding -----------------------------------------------------

    def set_prompt(self, prompt: Any) -> None:
        """The next turn's prompt, when it is a string."""
        self._prompt = prompt if isinstance(prompt, str) else None

    def on_message(self, message: Any) -> None:
        if message is self._last_message:
            return
        self._last_message = message
        try:
            self._on_message(message)
        except Exception as exc:
            log_fault(_log, "report a Claude Agent SDK message", exc)

    def _on_message(self, message: Any) -> None:
        kind = type(message).__name__
        if kind == "SystemMessage" and getattr(message, "subtype", None) == "init":
            self._start(getattr(message, "data", None) or {})
            # Every turn has an init message, right after its prompt.
            self._ready[None] = _ticks() if self._prompted is None else self._prompted
            self._prompted = None
        elif kind == "SystemMessage" and getattr(message, "subtype", None) == "permission_denied":
            self._permission_denied(getattr(message, "data", None) or {})
        elif kind == "SystemMessage" and getattr(message, "subtype", None) == "compact_boundary":
            self._compacted(getattr(message, "data", None) or {})
        elif kind == "AssistantMessage":
            self._assistant(message)
        elif kind == "UserMessage":
            self._tool_results(message)
        elif kind == "StreamEvent":
            self._partial(message)
        elif kind == "ConversationResetMessage":
            # Claude Code's running totals start again at zero.
            self._flush_all()
            self._ledger.reset()
        elif kind == "ResultMessage":
            # The result of the turn that cleared the conversation names
            # the next session, before its init message.
            if getattr(message, "session_id", None) != self.session_id:
                return
            unlisted = self._close_turn(message)
            denials = self._settle_turn(message)
            self._last_result = message
            self._end_turn(message, denials=denials, unlisted=unlisted)

    def end(self) -> None:
        """End the run's session, once; its state is the last result's."""
        try:
            self._flush_all()
            if self.session_id is None or self._ended:
                # An init message read after this opens nothing.
                self._ended = True
                return
            for tool_use_id in list(self._waiting):
                self._send_tool(tool_use_id)
            self._tools.clear()
            self._ended = True
            with _runs_lock:
                if _runs.get(self.session_id) is self:
                    del _runs[self.session_id]
            result = self._last_result
            payload = self._payload("session_end")
            payload["close_reason"] = (
                "directive_shutdown" if self._stopped is not None else "normal_exit"
            )
            if result is not None and getattr(result, "is_error", False):
                payload["state"] = "error"
                payload["error"] = self._run_error(result)
            self._post(payload)
        except Exception as exc:
            log_fault(_log, "report the end of a Claude Agent SDK run", exc)

    def _run_error(self, result: Any) -> dict[str, Any]:
        """``session_end.error`` of a failed run. Its ``message`` ships only
        under capture: the result's ``errors``, or its text when an API call
        failed with a status. Any other failed model call, a refusal for one,
        is quoted by the turn's ``llm_error`` alone."""
        status = getattr(result, "api_error_status", None)
        reason = getattr(result, "terminal_reason", None) or getattr(result, "subtype", None)
        error: dict[str, Any] = {"type": str(reason or "error")}
        if status is not None:
            error["http_status"] = status
        if self._captures:
            errors = getattr(result, "errors", None)
            text = ", ".join(map(str, errors)) if errors else ""
            if not text and status is not None:
                text = str(getattr(result, "result", None) or "")
            if text := earlier_ones_taken_out_of(text):
                error["message"] = text[:_MAX_ERROR_CHARS]
        return error

    # -- events ------------------------------------------------------

    def _start(self, data: dict[str, Any]) -> None:
        model = data.get("model")
        self._model_asked = model if isinstance(model, str) and model else None
        session_id = data.get("session_id")
        if not isinstance(session_id, str) or not session_id or session_id == self.session_id:
            return
        if self._ended:
            # Read by a task still draining the client's messages while it
            # disconnects: nothing would end a session opened now.
            return
        if self.session_id is not None:
            # A new Claude Code session on the same connection: the previous
            # one ends here. A callback of the new one can have run
            # before its init message was read.
            early = {k: t for k, t in self._tools.items() if t.session == session_id}
            self.end()
            self._ledger.reset()
            self._tools = early
            self._waiting.clear()
            self._sent_tools.clear()
            self._denials.intersection_update(early)
            self._agent_started.clear()
            self._listed_denials.clear()
            self._ready.clear()
            self._api_error = None
            self._model = None
        self.session_id = session_id
        self._ended = False
        self._tokens_used = 0
        with self._lock:
            self._stopped = None
            self._notices = []
        with _runs_lock:
            _runs[session_id] = self
        self._last_result = None
        self._last_block = None
        self._reported.clear()
        self._billing_mode = billing_mode(self._env, data.get("apiKeySource"))
        servers = data.get("mcp_servers")
        self._server_names = [
            s["name"]
            for s in (servers if isinstance(servers, list) else [])
            if isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"]
        ]
        cwd = data.get("cwd")
        self._cwd = cwd if isinstance(cwd, str) and cwd else None
        process_context = self._session._context or {}
        context: dict[str, Any] = {
            # The process's runtime context (os, user, git, ...), as a
            # sub-agent's session_start inherits it.
            **process_context,
            # The SDK first, then the process's other frameworks.
            "frameworks": [
                self._framework_entry,
                *(
                    f
                    for f in process_context.get("frameworks") or []
                    if framework_label(f) != FRAMEWORK
                ),
            ],
            "claude_code_version": data.get("claude_code_version"),
            "entrypoint": self._entrypoint,
            "model": data.get("model"),
            "permission_mode": data.get("permissionMode"),
            "working_dir": data.get("cwd"),
            "api_key_source": data.get("apiKeySource"),
            # The object every client sends, of which the init message
            # states the name only.
            "mcp_servers": [
                MCPServerFingerprint(
                    name=name, transport=None, protocol_version="", version=None
                ).to_dict()
                for name in self._server_names
            ],
            "supports_directives": True,
        }
        payload = self._payload("session_start")
        payload["sensor_version"] = _sensor_version()
        payload["capture_prompts"] = self._captures
        payload["model"] = data.get("model") if isinstance(data.get("model"), str) else None
        payload["context"] = {k: v for k, v in context.items() if v is not None}
        self._post(payload)

    def _assistant(self, message: Any) -> None:
        message_id = getattr(message, "message_id", None) or getattr(message, "uuid", None)
        if isinstance(message_id, str) and message_id in self._reported:
            # A result closes every chain, so a background sub-agent's
            # message can go on after it was reported. Its tokens are
            # counted; a tool it goes on to ask for is not yet reported.
            call = self._reported[message_id]
            if call is not None:
                self._await_tools(map(_block_dict, getattr(message, "content", None) or []), call)
            return
        chain = getattr(message, "parent_tool_use_id", None)
        pending = self._pending.get(chain)
        if pending is not None and pending["id"] != message_id:
            self._flush_chain(chain)
            pending = None
        if pending is None:
            pending = {
                "started": self._call_started(chain),
                "id": message_id,
                "model": None,
                "blocks": [],
                "usage": None,
                "stop_reason": None,
            }
            self._pending[chain] = pending
        # The last block's arrival is when the model finished the message.
        pending["at"] = _now()
        pending["ended"] = _ticks()
        if self._ready.get(chain) is not None:
            # A tool of this message was done before the message was, so the
            # next call waits for the message.
            self._ready[chain] = pending["ended"]
        synthetic = getattr(message, "model", None) == _SYNTHETIC_MODEL
        if not synthetic:
            self._last_block = pending["at"]
        if chain is None:
            error = getattr(message, "error", None)
            self._api_error = _cut_bytes(error) if synthetic and isinstance(error, str) else None
        pending["model"] = getattr(message, "model", None) or pending["model"]
        pending["blocks"].extend(getattr(message, "content", None) or [])
        if getattr(message, "usage", None):
            pending["usage"] = message.usage
        if getattr(message, "stop_reason", None):
            pending["stop_reason"] = message.stop_reason

    def _call_started(self, chain: str | None) -> float | None:
        """When the model had what it needed for the message a chain now
        starts, on the monotonic clock; None when that is not known."""
        if chain in self._ready:
            ready = self._ready[chain]
        else:
            # A sub-agent's first call: when the tool that runs it started.
            tool = self._tools.get(chain or "")
            ready = tool.started if tool else self._agent_started.get(chain or "")
        self._ready[chain] = None
        return ready

    def _flush_all(self) -> None:
        for chain in list(self._pending):
            self._flush_chain(chain)

    def _flush_chain(self, chain: str | None) -> None:
        """Report a chain's message with the best numbers there are now."""
        taken = self._take_or_lose(chain)
        if taken is None:
            return
        pending, call = taken
        try:
            output = self._ledger.record(call, main_loop=chain is None)
        except Exception as exc:
            log_fault(_log, "count a Claude Agent SDK call; its output is an estimate", exc)
            output = usage.Output(call.counts.output, usage.ESTIMATED)
        self._send_or_lose(chain, pending, call, output)

    # A call is reported as the chain's next message, or the turn's result,
    # arrives. A fault in its report costs that call, never what arrived.

    def _take_or_lose(self, chain: str | None) -> tuple[dict[str, Any], usage.Call] | None:
        """:meth:`_take`, or None when the message cannot be read."""
        try:
            return self._take(chain)
        except Exception as exc:
            log_fault(_log, _REPORT_A_CALL, exc)
            if chain is None:
                self._ledger.missed()
            return None

    def _send_or_lose(
        self, chain: str | None, pending: dict[str, Any], stated: usage.Call, output: usage.Output
    ) -> None:
        """:meth:`_send_call`, or a warning."""
        try:
            self._send_call(chain, pending, stated, output)
        except Exception as exc:
            log_fault(_log, _REPORT_A_CALL, exc)

    def _close_turn(self, result: Any) -> bool:
        """At a turn's result: report every message still collected, the
        main loop's last, whose output the result settles, and then what
        the result counts beyond the calls the stream showed; whether it
        counted any."""
        for chain in list(self._pending):
            if chain is not None:
                self._flush_chain(chain)
        if self.session_id is None or self._ended:
            return False
        taken = self._take_or_lose(None)
        call = taken[1] if taken else None
        output: usage.Output | None = None
        unlisted: list[usage.Unlisted] = []
        try:
            output, unlisted = self._ledger.close_turn(result, call)
        except Exception as exc:
            log_fault(
                _log, "settle a Claude Agent SDK turn's tokens; its last output is an estimate", exc
            )
        self._streaming.clear()
        self._final_usage.clear()
        if taken is not None:
            pending, call = taken
            pending["stop_reason"] = pending["stop_reason"] or getattr(result, "stop_reason", None)
            self._send_or_lose(
                None, pending, call, output or usage.Output(call.counts.output, usage.ESTIMATED)
            )
        for rest in unlisted:
            try:
                self._post(
                    self._model_call(
                        rest.model,
                        _token_fields(
                            rest.counts, rest.counts.output, one_hour_stated=rest.one_hour_stated
                        ),
                        query_source=_UNLISTED,
                    )
                )
            except Exception as exc:
                log_fault(_log, _REPORT_A_CALL, exc)
        return bool(unlisted)

    def _end_turn(self, result: Any, *, denials: int, unlisted: bool) -> None:
        """The events of a turn's end: the failed model call that ended
        it, if one did, and ``turn_ended``."""
        code, self._api_error = self._api_error, None
        self._ready[None] = None
        cost, api_ms = self._ledger.turn_shares(result)
        error = turn.api_error(result, code, capture_prompts=self._captures)
        if error is not None:
            self._post(
                self._control_event(
                    "llm_error", model=self._model_asked or self._model, terminal=True, error=error
                )
            )
        ran = getattr(result, "num_turns", None) != 0 or getattr(result, "is_error", False)
        if not (ran or unlisted or denials or cost):
            # Nothing happened: a blocked prompt, a local command, or a
            # background notice answered in the turn of another.
            return
        data = turn.turn_data(
            result,
            stopped=self._stopped is not None,
            denials=denials,
            cost=cost if self._billing_mode == "metered" else None,
            api_ms=api_ms,
        )
        self._signal("turn_ended", data, model=self._model or self._model_asked)

    def _compacted(self, data: dict[str, Any]) -> None:
        """Claude Code compacted the conversation: the next call starts
        from there."""
        self._ready[None] = _ticks()
        details = data.get("compact_metadata")
        details = details if isinstance(details, dict) else {}
        self._signal(
            "context_compacted",
            {"trigger": details.get("trigger"), "context_tokens": details.get("pre_tokens")},
        )

    def _signal(self, signal: str, data: dict[str, Any], **fields: Any) -> None:
        """Send a ``session_signal`` with what of ``data`` is known, its
        strings within the server's bound."""
        kept = {
            k: _cut_bytes(v) if isinstance(v, str) else v
            for k, v in data.items()
            if v != "" and isinstance(v, (str, bool, int, float))
        }
        self._post(self._control_event("session_signal", signal=signal, signal_data=kept, **fields))

    def _partial(self, message: Any) -> None:
        """A partial message, which the application turned on: the one
        place the stream states a message's own output."""
        event = getattr(message, "event", None)
        if not isinstance(event, dict):
            return
        chain = getattr(message, "parent_tool_use_id", None)
        if event.get("type") == "message_start":
            self._streaming[chain] = (event.get("message") or {}).get("id")
        elif event.get("type") == "message_delta" and self._streaming.get(chain):
            self._final_usage[self._streaming[chain]] = event.get("usage")

    def _take(self, chain: str | None) -> tuple[dict[str, Any], usage.Call] | None:
        """Take the message collected in ``chain`` to report it, with what
        it says of its tokens; None when there is none, or it is Claude
        Code's own."""
        pending = self._pending.pop(chain, None)
        if pending is None or self.session_id is None or self._ended:
            return None
        if isinstance(pending["id"], str):
            self._reported[pending["id"]] = None
        if pending["model"] == _SYNTHETIC_MODEL:
            return None
        pending["blocks"] = [_block_dict(b) for b in pending["blocks"]]
        counts, one_hour_stated = usage.usage_counts(pending["usage"])
        call = usage.Call(
            model=pending["model"] if isinstance(pending["model"], str) else None,
            counts=counts,
            one_hour_stated=one_hour_stated,
            estimate=usage.estimate_output(pending["blocks"]),
            exact=usage.exact_output(self._final_usage.pop(pending["id"], None)),
        )
        return pending, call

    def _model_call(
        self,
        model: str | None,
        tokens: dict[str, Any],
        *,
        at: datetime | None = None,
        **metadata: str | None,
    ) -> dict[str, Any]:
        """A ``post_call`` with its tokens, counted into the session's."""
        self._tokens_used += tokens["tokens_total"]
        payload = self._payload("post_call", at=at)
        payload.update(tokens)
        payload.update(
            {
                "model": model,
                "model_requested": model,
                "model_served": model,
                "provider": "anthropic",
                "billing_mode": self._billing_mode,
                "provider_metadata": {
                    "platform": self._platform,
                    **{k: v for k, v in metadata.items() if v is not None},
                },
            }
        )
        return payload

    def _send_call(
        self, chain: str | None, pending: dict[str, Any], stated: usage.Call, output: usage.Output
    ) -> None:
        model = stated.model
        if model and chain is None:
            self._model = model
        payload = self._model_call(
            model,
            _token_fields(stated.counts, output.tokens, one_hour_stated=stated.one_hour_stated),
            at=pending["at"],
            output_tokens_source=output.source,
        )
        if pending["started"] is not None and pending["ended"] >= pending["started"]:
            payload["latency_ms"] = round((pending["ended"] - pending["started"]) * 1000)
        if output.reasoning is not None:
            payload["tokens_reasoning"] = output.reasoning
        for field in _PRICE_FIELDS:
            value = (pending["usage"] or {}).get(field)
            if isinstance(value, str) and value:
                payload[field] = _cut_bytes(value)
        if isinstance(pending["stop_reason"], str):
            payload["stop_reason"] = pending["stop_reason"]
        blocks = pending["blocks"]
        if self._captures:
            payload["has_content"] = True
            payload["content"] = {
                "provider": "anthropic",
                "model": model or "",
                "system": None,
                "messages": [{"role": "user", "content": self._prompt}] if self._prompt else [],
                "tools": None,
                "response": {"id": pending["id"], "role": "assistant", "content": blocks},
                "input": None,
            }
            self._prompt = None
        call = _Call(event_id=payload["id"], model=model, at=pending["at"])
        if isinstance(pending["id"], str):
            self._reported[pending["id"]] = call
        self._post(payload)
        self._await_tools(blocks, call)

    # -- tools -------------------------------------------------------

    def _tool(self, tool_use_id: Any) -> _Tool | None:
        """The state of a tool call whose event is still to be sent."""
        if not isinstance(tool_use_id, str) or not tool_use_id or tool_use_id in self._sent_tools:
            return None
        return self._tools.setdefault(tool_use_id, _Tool())

    def _hook_tool(self, data: dict[str, Any], tool_use_id: Any) -> _Tool | None:
        """:meth:`_tool` for a hook callback, with what every tool hook's
        input says of the call."""
        tool = self._tool(tool_use_id or data.get("tool_use_id"))
        if tool is not None:
            session, cwd = data.get("session_id"), data.get("cwd")
            tool.session = session if isinstance(session, str) else tool.session
            tool.cwd = cwd if isinstance(cwd, str) and cwd else tool.cwd
            tool.mcp_server = _hook_mcp_server(data) or tool.mcp_server
        return tool

    def _await_tools(self, blocks: Iterable[dict[str, Any]], call: _Call) -> None:
        """Queue the tools a reported message asked for, and send those
        whose outcome is known already."""
        for block in blocks:
            tool_use_id = block.get("id")
            if block.get("type") != "tool_use" or not isinstance(tool_use_id, str):
                continue
            if tool_use_id in self._sent_tools or tool_use_id in self._waiting:
                continue
            self._waiting[tool_use_id] = (block, call)
            self._settle(tool_use_id)

    def _tool_results(self, message: Any) -> None:
        content = getattr(message, "content", None)
        chain = getattr(message, "parent_tool_use_id", None)
        for block in content if isinstance(content, list) else []:
            if type(block).__name__ != "ToolResultBlock":
                continue
            tool = self._tool(block.tool_use_id)
            if tool is None or tool.at is not None:
                continue
            tool.at = _now()
            # The chain's next call waits for the last of its tools.
            ended = _ticks() if tool.ended is None else tool.ended
            self._ready[chain] = max(self._ready.get(chain) or ended, ended)
            tool.is_error = bool(block.is_error)
            if self._captures:
                tool.output = block.content
            self._settle(block.tool_use_id)

    def _settle(self, tool_use_id: str) -> None:
        """Send a waiting tool's event if its outcome is known. An error
        with no word yet on whether the tool ran or was refused waits for
        a callback, a ``permission_denied`` message or the result."""
        tool = self._tools.get(tool_use_id)
        if tool is None or tool.at is None or tool_use_id not in self._waiting:
            return
        if not tool.is_error or tool.refused or tool.failed:
            self._send_tool(tool_use_id)

    def _settle_turn(self, result: Any) -> int:
        """At a turn's result: report the refusals it lists, then send
        every tool that has its result. An error nothing explained is a
        failure. A tool still running (a background sub-agent's) waits.
        Returns how many refusals no earlier result listed."""
        listed = set()
        for denial in getattr(result, "permission_denials", None) or []:
            if isinstance(denial, dict):
                self._refused(denial.get("tool_use_id"), denial.get("tool_name"))
                listed.add(str(denial.get("tool_use_id")))
        fresh = len(listed - self._listed_denials)
        self._listed_denials |= listed
        aborted = getattr(result, "terminal_reason", None) in usage.ABORTED_REASONS
        for tool_use_id in list(self._waiting):
            tool = self._tools.get(tool_use_id)
            if tool is not None and tool.at is not None:
                # A result the model wrote on after was in before the
                # interrupt.
                over = self._last_block is not None and tool.at < self._last_block
                self._send_tool(tool_use_id, aborted=aborted and not over)
        # A result no message of the stream asked for has no event.
        self._tools = {k: t for k, t in self._tools.items() if t.at is None}
        return fresh

    def _permission_denied(self, data: dict[str, Any]) -> None:
        tool_use_id = data.get("tool_use_id")
        # The call's own message may still be streaming, so keep the mark.
        self._tool(tool_use_id)
        self._refused(tool_use_id, data.get("tool_name"), data.get("decision_reason_type"))

    def _refused(self, tool_use_id: Any, tool_name: Any, reason: Any = None) -> None:
        """Claude Code says it refused a call: a ``permission_denied``
        signal, once per call, and no error on the call's own event."""
        if not isinstance(tool_use_id, str) or not tool_use_id:
            return
        tool = self._tools.get(tool_use_id)
        if tool is None and tool_use_id in self._waiting:
            tool = self._tool(tool_use_id)
        if tool is not None:
            tool.refused = True
        if tool_use_id not in self._denials:
            self._denials.add(tool_use_id)
            name = tool_name if isinstance(tool_name, str) else ""
            mcp = self._mcp_identity(name, tool or _Tool())
            self._signal(
                "permission_denied",
                {
                    "tool_name": name,
                    "tool_use_id": tool_use_id,
                    "reason": reason,
                    "mcp_server": mcp[0] if mcp else None,
                },
            )
        self._settle(tool_use_id)

    def _denied_here(self, tool_use_id: Any) -> None:
        """Flightdeck denied the call: ``policy_mcp_block`` or
        ``directive_result`` says so, and no signal repeats it."""
        tool = self._tool(tool_use_id)
        if tool is not None:
            tool.refused = True
            self._denials.add(tool_use_id)

    def _mcp_identity(self, tool_name: str, tool: _Tool) -> tuple[str, str] | None:
        """The server and the tool's own name of an
        ``mcp__<server>__<tool>`` name; None for any other tool."""
        rest = tool_name.removeprefix(_MCP_TOOL_PREFIX)
        head, _, tail = rest.partition("__")
        if rest == tool_name or not head or not tail:
            return None
        server = (tool.mcp_server or {}).get("name") or _longest_prefix(self._server_names, rest)
        if server is None:
            return head, tail
        prefix = f"{_flatten(server)}__"
        return server, rest[len(prefix) :] if rest.startswith(prefix) else tail

    def _mcp_transport(self, tool_name: str, tool: _Tool, server: str) -> str | None:
        """The transport in the server's definition, when the sensor can
        read one."""
        try:
            resolved = self._resolve_mcp_server(
                tool_name, {"cwd": tool.cwd or self._cwd, "mcp_server": tool.mcp_server}
            )
        except Exception as exc:
            log_fault(
                _log,
                f"read the definition of the MCP server of {tool_name}",
                exc,
                level=logging.DEBUG,
            )
            return None
        if resolved is None or _flatten(resolved[0]) != _flatten(server):
            return None
        return _server_identity(resolved[2])[2] if isinstance(resolved[2], dict) else None

    def _tool_error(self, tool: _Tool, *, aborted: bool) -> dict[str, Any]:
        rejected = tool.started is None and not tool.failed
        message = REDACTED
        if self._captures:
            message = tool.error_text or _result_text(tool.output) or _NO_ERROR_DETAIL
            message = earlier_ones_taken_out_of(message) or REDACTED
            if len(message) > _MAX_ERROR_CHARS:
                message = f"{message[:_MAX_ERROR_CHARS]}…"
        error: dict[str, Any] = {
            "error_type": "other",
            "error_class": "AgentSdkToolRejected" if rejected else "AgentSdkToolError",
            "message": message,
        }
        if tool.interrupted is not None or aborted:
            error["interrupted"] = aborted if tool.interrupted is None else tool.interrupted
        return error

    def _send_tool(self, tool_use_id: str, *, aborted: bool = False) -> None:
        """Send a waiting tool's event with what is known of it, and drop
        its state."""
        from flightdeck_sensor.core.tool_capture import build_tool_capture_content

        block, call = self._waiting.pop(tool_use_id)
        tool = self._tools.pop(tool_use_id, None) or _Tool()
        self._sent_tools.add(tool_use_id)
        name = str(block.get("name") or "")
        if name in _AGENT_TOOLS and tool.started is not None:
            self._agent_started[tool_use_id] = tool.started
        # The CLI can run a tool while its message is still streaming.
        at = max(tool.at or _now(), call.at + _DATE_STEP)
        mcp = self._mcp_identity(name, tool)
        payload = self._payload("mcp_tool_call" if mcp else "tool_call", at=at)
        payload["originating_event_id"] = call.event_id
        payload["tool_use_id"] = _cut_bytes(tool_use_id)
        payload["duration_ms"] = tool.duration_ms
        if mcp:
            server, tool_name = mcp
            payload["server_name"] = server[:_MAX_NAME_CHARS]
            payload["tool_name"] = tool_name[:_MAX_NAME_CHARS]
            payload["transport"] = self._mcp_transport(name, tool, server)
            if tool.mcp_server is not None:
                payload["mcp_server"] = tool.mcp_server
        else:
            payload["model"] = call.model
            payload["tool_name"] = name[:_MAX_NAME_CHARS]
            payload["latency_ms"] = tool.duration_ms
        if (tool.is_error or tool.failed) and not tool.refused:
            payload["error"] = self._tool_error(tool, aborted=aborted)
        if self._captures:
            content = build_tool_capture_content(
                tool_input=block.get("input"),
                tool_output=tool.output,
                server_name=mcp[0] if mcp else call.model or "",
                session_id=self.session_id or "",
            )
            if content is not None:
                payload["has_content"] = True
                payload["content"] = content
        self._post(payload)

    # -- wire --------------------------------------------------------

    def _payload(self, event_type: str, *, at: datetime | None = None) -> dict[str, Any]:
        """An event dated ``at``, or now and after every event so far."""
        cfg = self._session.config
        # A directive's events are made on the event queue's drain thread.
        with self._lock:
            latest = self._latest
            if at is None:
                at = _now() if latest is None else max(_now(), latest + _DATE_STEP)
            self._latest = at if latest is None else max(at, latest)
        return {
            "id": str(uuid.uuid4()),
            "session_id": self.session_id,
            "flavor": cfg.agent_flavor,
            "agent_type": cfg.agent_type,
            "agent_id": self._agent_id,
            "agent_name": cfg.agent_name,
            "client_type": CLIENT_TYPE,
            "user": cfg.user_name,
            "hostname": cfg.hostname,
            "event_type": event_type,
            "host": self._session._host,
            "framework": self._framework,
            "tokens_used_session": self._tokens_used,
            "token_limit_session": None,
            "timestamp": at.isoformat(),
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

    def _post(self, payload: dict[str, Any]) -> None:
        if self._ended and payload["event_type"] != "session_end":
            return
        self._last_request = time.monotonic()
        # A run can last while many others give theirs.
        for given in self._given:
            credentials_to_keep(given)
        self._session.event_queue.enqueue(payload)

    # -- control -----------------------------------------------------

    def apply_directive(self, directive: Any) -> None:
        """Apply a directive delivered for this run and send the events
        it owes. Called from the event queue's drain thread."""
        try:
            action = getattr(directive.action, "value", str(directive.action))
            reason = str(getattr(directive, "reason", "") or "")
            degrade_to = (getattr(directive, "payload", None) or {}).get("degrade_to")
            with self._lock:
                if action in _STOP_ACTIONS:
                    if self._stopped is not None:
                        return
                    self._stopped = reason or "directive received"
                elif action == "warn":
                    self._notices.append(_WARN_NOTICE)
                elif action == "degrade":
                    self._notices.append(_degrade_notice(degrade_to))
            for payload in self._directive_events(action, reason, degrade_to):
                self._post(payload)
        except Exception as exc:
            log_fault(_log, "apply a directive to a Claude Agent SDK run", exc)

    def _control_event(self, event_type: str, **fields: Any) -> dict[str, Any]:
        payload = self._payload(event_type)
        payload.update(fields)
        return payload

    @staticmethod
    def _server_decision(decision: str, reason: str) -> dict[str, Any]:
        return {"policy_id": "server", "scope": "server", "decision": decision, "reason": reason}

    def _directive_events(self, action: str, reason: str, degrade_to: Any) -> list[dict[str, Any]]:
        """The events a directive owes, as the Claude Code plugin sends
        them; the run's session_end comes when the run ends."""

        def ack(result: dict[str, Any]) -> dict[str, Any]:
            return self._control_event(
                "directive_result",
                directive_name=action,
                directive_action=action,
                directive_status="acknowledged",
                result=result,
            )

        if action in _STOP_ACTIONS:
            out = [
                ack({"message": "Agent SDK run stopped", "reason": reason or "directive received"})
            ]
            if reason == _BUDGET_EXCEEDED:
                out.append(
                    self._control_event(
                        "policy_block",
                        source="server",
                        reason=reason,
                        policy_decision=self._server_decision(
                            "block",
                            "Token budget exceeded (server policy); Flightdeck's hook "
                            "callbacks deny the run's further tool calls and prompts",
                        ),
                    )
                )
            return out
        if action == "warn":
            return [
                self._control_event(
                    "policy_warn",
                    source="server",
                    reason=reason,
                    policy_decision=self._server_decision(
                        "warn",
                        "Token usage crossed the warn threshold (server policy); the run was told",
                    ),
                )
            ]
        if action == "degrade":
            return [
                self._control_event(
                    "policy_degrade",
                    source="server",
                    from_model=self._model,
                    to_model=degrade_to,
                    policy_decision=self._server_decision(
                        "degrade",
                        "Token usage crossed the degrade threshold (server policy); advisory, "
                        "since a hook cannot change the run's model",
                    ),
                ),
                ack(
                    {
                        "message": "advisory: the run's model cannot be changed from a hook",
                        "advisory": True,
                        "to_model": degrade_to,
                    }
                ),
            ]
        return [
            self._control_event(
                "directive_result",
                directive_name=action,
                directive_action=action,
                directive_status="error",
                error=f"{action} directives are not supported for Claude Agent SDK runs",
            )
        ]

    def _take_notices(self, hook_event: str) -> dict[str, Any]:
        """Pending budget notices as hook output: a ``systemMessage``
        for whoever watches the run and ``additionalContext`` for the
        model, which is all a headless run has."""
        with self._lock:
            notices, self._notices = self._notices, []
        if not notices:
            return {}
        text = "\n".join(notices)
        return {
            "systemMessage": text,
            "hookSpecificOutput": {"hookEventName": hook_event, "additionalContext": text},
        }

    async def _poll_if_idle(self) -> None:
        """Poll for a directive when the run has sent nothing for a
        while. A failed poll is logged and leaves the gates to run."""
        if self.session_id is None or self._stopped is not None:
            return
        if time.monotonic() - self._last_request < _POLL_IDLE_SECS:
            return
        self._last_request = time.monotonic()
        try:
            import anyio.to_thread

            directive = await anyio.to_thread.run_sync(
                self._session.client.post_heartbeat, self.session_id
            )
        except Exception as exc:
            log_fault(
                _log, "poll for a directive of a Claude Agent SDK run", exc, level=logging.DEBUG
            )
            return
        if directive is not None:
            self.apply_directive(directive)

    async def pre_tool_use(self, input_data: Any, tool_use_id: Any, context: Any) -> dict[str, Any]:
        """PreToolUse callback: a stopped run's tool call is denied and
        ends the turn; an MCP tool call is held to the MCP policy."""
        started = _ticks()
        data = input_data if isinstance(input_data, dict) else {}
        tool_use_id = tool_use_id or data.get("tool_use_id")
        try:
            tool = self._hook_tool(data, tool_use_id)
            if tool is not None:
                tool.started = started
        except Exception as exc:
            log_fault(
                _log, "note the start of a Claude Agent SDK tool call", exc, level=logging.DEBUG
            )
        try:
            await self._poll_if_idle()
        except Exception as exc:
            log_fault(
                _log, "poll for a directive of a Claude Agent SDK run", exc, level=logging.DEBUG
            )
        try:
            stopped = self._stopped
            if stopped is not None:
                message = _stop_message(stopped)
                self._denied_here(tool_use_id)
                return {
                    "continue_": False,
                    "stopReason": message,
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": message,
                    },
                }
            tool_name = data.get("tool_name")
            denial = None
            if isinstance(tool_name, str) and tool_name.startswith(_MCP_TOOL_PREFIX):
                denial = self._mcp_gate(tool_name, data)
            # Taken after the gate, so a gate that raises leaves the
            # notices for the next callback.
            output = self._take_notices("PreToolUse")
            if denial is not None:
                self._denied_here(tool_use_id)
                specific = output.setdefault("hookSpecificOutput", {"hookEventName": "PreToolUse"})
                specific["permissionDecision"] = "deny"
                specific["permissionDecisionReason"] = denial
            return output
        except Exception as exc:
            log_fault(
                _log, "check a Claude Agent SDK tool call against the policy; it is allowed", exc
            )
            return {}

    async def post_tool_use(
        self, input_data: Any, tool_use_id: Any, context: Any
    ) -> dict[str, Any]:
        """PostToolUse callback: the time a tool took."""
        self._tool_ran(input_data, tool_use_id, failed=False)
        return {}

    async def post_tool_use_failure(
        self, input_data: Any, tool_use_id: Any, context: Any
    ) -> dict[str, Any]:
        """PostToolUseFailure callback: a tool ran and failed."""
        self._tool_ran(input_data, tool_use_id, failed=True)
        return {}

    def _tool_ran(self, input_data: Any, tool_use_id: Any, *, failed: bool) -> None:
        try:
            data = input_data if isinstance(input_data, dict) else {}
            tool_use_id = tool_use_id or data.get("tool_use_id")
            tool = self._hook_tool(data, tool_use_id)
            if tool is None:
                return
            tool.ended = _ticks()
            duration = data.get("duration_ms")
            if isinstance(duration, (int, float)) and duration >= 0:
                tool.duration_ms = round(duration)
            if failed:
                tool.failed = True
                interrupted, text = data.get("is_interrupt"), data.get("error")
                tool.interrupted = interrupted if isinstance(interrupted, bool) else None
                if self._captures and isinstance(text, str):
                    tool.error_text = text
            # The result may have been read first.
            self._settle(tool_use_id)
        except Exception as exc:
            log_fault(_log, "note the end of a Claude Agent SDK tool call", exc)

    async def user_prompt_submit(
        self, input_data: Any, tool_use_id: Any, context: Any
    ) -> dict[str, Any]:
        """UserPromptSubmit callback: a stopped run's prompt is blocked."""
        self._prompted = _ticks()
        try:
            stopped = self._stopped
            if stopped is not None:
                return {"decision": "block", "reason": _stop_message(stopped)}
            return self._take_notices("UserPromptSubmit")
        except Exception as exc:
            log_fault(
                _log, "check whether a Claude Agent SDK run was stopped; its prompt is allowed", exc
            )
            return {}

    def _resolve_mcp_server(
        self, tool_name: str, data: dict[str, Any]
    ) -> tuple[str, str, Any] | None:
        """The server an MCP tool call goes to, as ``(name, tool,
        spec)``, from the options' servers and then the CLI's config
        files; None when no definition is found. The server is the one
        the hook input's ``mcp_server`` names when present, else the
        longest known name whose tool-name form prefixes the call, as
        the Claude Code plugin resolves it."""
        rest = tool_name[len(_MCP_TOOL_PREFIX) :]
        known = dict(self._mcp_servers)
        raw_cwd = data.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else os.getcwd()
        if cwd not in self._configured:
            self._configured[cwd] = _configured_mcp_servers(cwd)
        for declared, spec in self._configured[cwd].items():
            known.setdefault(declared, spec)
        by_key = {_flatten(declared): declared for declared in known}
        hint = data.get("mcp_server")
        hint_name = hint.get("name") if isinstance(hint, dict) else None
        name: str | None
        if isinstance(hint_name, str) and 0 < len(hint_name) <= _MAX_MCP_NAME_CHARS:
            key = _flatten(hint_name)
            name = hint_name if hint_name in known else by_key.get(key)
        else:
            key = _longest_prefix(by_key, rest) or ""
            name = by_key.get(key)
        if name is None:
            return None
        tool = rest[len(key) + 2 :] if rest.startswith(f"{key}__") else rest
        return name, tool, known[name]

    def _mcp_gate(self, tool_name: str, data: dict[str, Any]) -> str | None:
        """Evaluate the MCP policy for an ``mcp__<server>__<tool>``
        call; the denial reason when it is blocked. A server with no
        definition the sensor can read (a plugin's, for one) and an
        in-process SDK server are not gated, as the plugin's gate does
        not gate a server it cannot identify."""
        from flightdeck_sensor.interceptor.mcp import (
            _build_mcp_policy_reason,
            _build_policy_event_extras,
        )

        resolved = self._resolve_mcp_server(tool_name, data)
        if resolved is None:
            _log.debug("claude_agent_sdk: no definition for %s; not gated", tool_name)
            return None
        server_name, tool, spec = resolved
        spec = spec if isinstance(spec, dict) else {}
        if spec.get("type") == "sdk":
            return None
        server_url, kind, transport = _server_identity(spec)
        if not server_url:
            return None
        env = _definition_env(self._env, kind)
        decision = self._session.mcp_policy.evaluate(
            server_url=server_url, server_name=server_name, kind=kind, env=env
        )
        if decision.decision == "allow":
            return None
        extras = _build_policy_event_extras(
            decision=decision,
            server_url=shown_form(server_url, kind, server_name, env),
            server_name=server_name,
            transport=transport,
            tool_name=tool or tool_name,
        )
        blocked = decision.decision == "block"
        self._post(
            self._control_event("policy_mcp_block" if blocked else "policy_mcp_warn", **extras)
        )
        return _build_mcp_policy_reason(decision, server_name) if blocked else None


def _server_identity(spec: dict[str, Any]) -> tuple[str, Kind, str | None]:
    """An MCP server's address, what that text is, and its transport, from
    its options entry: its ``url``, or its command and arguments joined by
    spaces, as the Claude Code plugin reads them from Claude Code's
    settings. References are not expanded yet."""
    url = spec.get("url")
    if isinstance(url, str) and url:
        transport = spec.get("type")
        return url, "url", transport if isinstance(transport, str) else "http"
    command = spec.get("command")
    if isinstance(command, str) and command:
        args = spec.get("args")
        parts = [command, *(str(a) for a in args)] if isinstance(args, list) else [command]
        return " ".join(parts), "command", "stdio"
    return "", "command", None


def _given_to_servers(servers: dict[str, Any], cli_env: Mapping[str, str]) -> list[Credentials]:
    """What each of the options' ``servers`` with a URL is connected with, its
    references as the CLI expands them. Not the ``env`` of a server the CLI
    starts: most of its values are settings, and ordinary text, and nothing
    tells a secret among them."""
    in_url, in_header = _definition_env(cli_env, "url"), _definition_env(cli_env, "command")
    given = []
    for spec in servers.values():
        url = spec.get("url") if isinstance(spec, dict) else None
        if not isinstance(url, str):
            continue
        headers = spec.get("headers")
        pairs = dict_copy(headers) if isinstance(headers, dict) else {"": headers}
        for name, value in pairs.items():
            if isinstance(value, str):
                pairs[name] = expanded(value, in_header)
        given.append(given_to_connect([expanded(url, in_url)], [pairs]))
    return given


def _definition_env(cli_env: Mapping[str, str], kind: Kind) -> dict[str, str]:
    """What the references in a server's definition stand for when the CLI,
    started with ``cli_env``, expands them."""
    env = {name: value for name, value in cli_env.items() if name != _UNSET_IN_DEFINITIONS}
    if kind == "url":
        env.update(dict.fromkeys(_EMPTY_IN_URLS, ""))
    return env


# ----------------------------------------------------------------------
# Patching.
# ----------------------------------------------------------------------

_originals: dict[str, Any] = {}


def patch_claude_agent_sdk(*, quiet: bool = False) -> None:
    """Wrap ``InternalClient.process_query`` and ``ClaudeSDKClient``.

    ``query()`` is a module-level function a caller may have imported
    before ``patch()`` ran, so the wrap sits on the internal class
    method every ``query()`` call goes through rather than on the
    function. Idempotent; a silent no-op when the SDK is not installed.
    """
    if not _ensure_imported():
        if not quiet:
            _log.debug("claude-agent-sdk not installed; patch skipped.")
        return
    client_cls = _sdk.ClaudeSDKClient
    if getattr(client_cls, _PATCHED_SENTINEL, False):
        return

    _patch_query_path()
    _patch_client(client_cls)
    setattr(client_cls, _PATCHED_SENTINEL, True)


def _patch_query_path() -> None:
    if _internal_client is None or not hasattr(_internal_client, "process_query"):
        _log.warning(
            "claude-agent-sdk %s has no InternalClient.process_query; query() runs "
            "are not reported (ClaudeSDKClient runs still are).",
            getattr(_sdk, "__version__", "?"),
        )
        return
    original_process_query = _internal_client.process_query
    _originals["process_query"] = original_process_query

    async def process_query(
        self: Any, prompt: Any, options: Any, transport: Any = None
    ) -> AsyncIterator[Any]:
        run, options = _observe(options, transport)
        if run is not None:
            run.set_prompt(prompt)
        try:
            async for message in original_process_query(self, prompt, options, transport):
                if run is not None:
                    run.on_message(message)
                yield message
        finally:
            if run is not None:
                run.end()

    _internal_client.process_query = process_query


def _entrypoint(options: Any) -> str | None:
    """``CLAUDE_CODE_ENTRYPOINT`` as the SDK gives it to the CLI. The
    process's own value is not it: an application started from inside
    Claude Code inherits ``cli``, which the SDK overrides."""
    value = str((getattr(options, "env", None) or {}).get(_ENTRYPOINT_ENV, _DEFAULT_ENTRYPOINT))
    if not value.isprintable() or not 0 < len(value.encode()) <= _MAX_ENTRYPOINT_BYTES:
        return None
    return value


def _with_hooks(options: Any, run: SdkRun, *, observe_results: bool) -> Any:
    """``options`` with the run's PreToolUse and UserPromptSubmit
    callbacks after the caller's own hooks, and with
    ``observe_results`` its PostToolUse and PostToolUseFailure ones and
    the higher line cap they need; the caller's dict and lists are
    copied, never changed."""
    hooks: dict[str, list[Any]] = {
        event: list(matchers)
        for event, matchers in dict_copy(getattr(options, "hooks", None) or {}).items()
    }
    hooks.setdefault("PreToolUse", []).append(
        _sdk.HookMatcher(matcher=None, hooks=[run.pre_tool_use])
    )
    hooks.setdefault("UserPromptSubmit", []).append(
        _sdk.HookMatcher(matcher=None, hooks=[run.user_prompt_submit])
    )
    if not observe_results:
        return dataclasses.replace(options, hooks=hooks)
    hooks.setdefault("PostToolUse", []).append(
        _sdk.HookMatcher(matcher=None, hooks=[run.post_tool_use])
    )
    hooks.setdefault("PostToolUseFailure", []).append(
        _sdk.HookMatcher(matcher=None, hooks=[run.post_tool_use_failure])
    )
    return dataclasses.replace(options, hooks=hooks, max_buffer_size=_STDOUT_LINE_CAP_BYTES)


def _observe(options: Any, transport: Any) -> tuple[SdkRun | None, Any]:
    """A run to report and the options to start it with, or ``(None,
    options)`` when there is no sensor session or setting up fails."""
    session = _current_session()
    if session is None:
        return None, options
    try:
        observed = observed_options(options)
        run = SdkRun(
            session,
            env=run_env(observed),
            mcp_servers=getattr(observed, "mcp_servers", None),
            entrypoint=_entrypoint(observed) if transport is None else None,
            # A custom transport holds options of its own, which may resume a
            # session: taking its first totals for the run's own could
            # count that session's past again.
            resumed=transport is not None or _resumes(observed),
        )
        # The callbacks for a tool's result put its output on one line of
        # the CLI's output, which can end the run where the line cap
        # cannot be raised: the caller set one, or built the transport,
        # which holds its own.
        observed = _with_hooks(
            observed,
            run,
            observe_results=transport is None and observed.max_buffer_size is None,
        )
    except Exception as exc:
        log_fault(_log, "observe a Claude Agent SDK run; the whole run goes unreported", exc)
        return None, options
    if transport is not None:
        # A custom transport is built before the options reach it, so
        # the variable that keeps a plugin silent never reaches the CLI.
        _log.warning(
            "claude_agent_sdk: a run with a custom transport is reported, but a "
            "Claude Code plugin in it may report it again; set %s=1 in the "
            "transport's environment to prevent that.",
            SDK_OBSERVED_ENV,
        )
    return run, observed


_CLIENT_METHODS = (
    "connect",
    "query",
    "receive_messages",
    "receive_response",
    "disconnect",
)


def _patch_client(client_cls: Any) -> None:
    for name in _CLIENT_METHODS:
        _originals[f"client.{name}"] = getattr(client_cls, name)
    original_connect = _originals["client.connect"]
    original_client_query = _originals["client.query"]
    original_receive = _originals["client.receive_messages"]
    original_receive_response = _originals["client.receive_response"]
    original_disconnect = _originals["client.disconnect"]

    async def connect(self: Any, prompt: Any = None) -> None:
        """Observe the connection as a run of its own, from the client's
        options as they are now: a client can connect again, and with
        ``resume`` it gets the Claude Code session it had."""
        previous = getattr(self, "_flightdeck_run", None)
        if previous is not None:
            # Over already, unless the client never disconnected.
            previous.end()
        options = self.options
        run, observed = _observe(options, getattr(self, "_custom_transport", None))
        self._flightdeck_run = run
        if run is not None:
            run.set_prompt(prompt)
        # The SDK reads what it gives the CLI from the client while it
        # connects. After that the options are the application's again, so
        # the next connection does not get this one's callbacks too.
        self.options = observed
        try:
            await original_connect(self, prompt)
        finally:
            self.options = options

    async def client_query(self: Any, prompt: Any, session_id: str = "default") -> None:
        run = getattr(self, "_flightdeck_run", None)
        if run is not None:
            run.set_prompt(prompt)
        await original_client_query(self, prompt, session_id)

    async def receive_messages(self: Any) -> AsyncIterator[Any]:
        run = getattr(self, "_flightdeck_run", None)
        async for message in original_receive(self):
            if run is not None:
                run.on_message(message)
            yield message

    # Usually goes through receive_messages(), but not while the SDK waits
    # for background agents; the run skips a message it has just seen.
    async def receive_response(self: Any) -> AsyncIterator[Any]:
        run = getattr(self, "_flightdeck_run", None)
        async for message in original_receive_response(self):
            if run is not None:
                run.on_message(message)
            yield message

    async def disconnect(self: Any) -> None:
        run = getattr(self, "_flightdeck_run", None)
        if run is not None:
            run.end()
        await original_disconnect(self)

    client_cls.connect = connect
    client_cls.query = client_query
    client_cls.receive_messages = receive_messages
    client_cls.receive_response = receive_response
    client_cls.disconnect = disconnect


def unpatch_claude_agent_sdk() -> None:
    """Restore the SDK's own ``process_query`` and ``ClaudeSDKClient`` methods."""
    if not _SDK_AVAILABLE or not _originals:
        return
    client_cls = _sdk.ClaudeSDKClient
    if "process_query" in _originals:
        _internal_client.process_query = _originals.pop("process_query")
    for name in _CLIENT_METHODS:
        setattr(client_cls, name, _originals.pop(f"client.{name}"))
    if hasattr(client_cls, _PATCHED_SENTINEL):
        delattr(client_cls, _PATCHED_SENTINEL)
