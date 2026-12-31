"""What the result of a Claude Agent SDK turn says of the turn beyond its
calls (ARCHITECTURE.md, Sensor > Claude Agent SDK, The end of a turn): the
data of its ``turn_ended`` signal, and the error of a model call that
ended it.

Nothing here imports the SDK: a result is read by attribute.
"""

from __future__ import annotations

import re
from typing import Any

from flightdeck_sensor.core.errors import (
    _ERROR_MESSAGE_MAX_LEN,
    _RETRYABLE,
    ErrorClassification,
    ErrorType,
    _override_from_status_and_code,
)
from flightdeck_sensor.interceptor.claude_agent_sdk_usage import ABORTED_REASONS
from flightdeck_sensor.interceptor.tool_credentials import earlier_ones_taken_out_of

# ``outcome`` of a turn someone stopped, whatever the source of the signal.
_INTERRUPTED = "interrupted"
# The terminal_reason of a turn a hook ended.
_HOOK_STOPPED = "hook_stopped"
# The terminal_reason of a turn a failed model call ended.
_API_ERROR = "api_error"
# The ``origin.kind`` of a prompt a person sent.
_HUMAN = "human"
# cost_basis when a turn's models were priced on different ones.
_MIXED = "mixed"

_HTTP_BAD_REQUEST = 400
_HTTP_SERVER_ERRORS = range(500, 600)
_HTTP_STATUSES = range(100, 600)
_HTTP_OVERLOADED = 529

# Claude Code's ``error`` values, as its plugin maps them
# (plugin/hooks/scripts/claude_code/stop_failure.mjs). A value Claude Code
# adds later is ``other``, with the original kept in provider_error_code.
CODE_TO_TYPE: dict[str, ErrorType] = {
    "rate_limit": ErrorType.RATE_LIMIT,
    "overloaded": ErrorType.OVERLOADED,
    "authentication_failed": ErrorType.AUTHENTICATION,
    "cloud_credential_error": ErrorType.AUTHENTICATION,
    "oauth_org_not_allowed": ErrorType.PERMISSION,
    "account_on_hold": ErrorType.PERMISSION,
    "billing_error": ErrorType.QUOTA_EXCEEDED,
    "invalid_request": ErrorType.INVALID_REQUEST,
    "model_not_found": ErrorType.NOT_FOUND,
    "server_error": ErrorType.API_ERROR,
    "max_output_tokens": ErrorType.OTHER,
    "unknown": ErrorType.OTHER,
}
# The fixed openings of Claude Code's own messages that say more than its
# coarse value does, as the plugin reads them: a full context window comes
# as invalid_request, a used-up allowance as rate_limit. The text is read
# for this only.
_OPENING_TO_TYPE = (
    (re.compile(r"prompt is too long", re.I), ErrorType.CONTEXT_OVERFLOW),
    (re.compile(r"you've hit your [a-z ]*limit", re.I), ErrorType.QUOTA_EXCEEDED),
    (re.compile(r"api error: usage credits required", re.I), ErrorType.QUOTA_EXCEEDED),
)
_STATUS_TO_TYPE: dict[int, ErrorType] = {
    _HTTP_BAD_REQUEST: ErrorType.INVALID_REQUEST,
    401: ErrorType.AUTHENTICATION,
    403: ErrorType.PERMISSION,
    404: ErrorType.NOT_FOUND,
    429: ErrorType.RATE_LIMIT,
}


def _cost_basis(result: Any) -> str | None:
    """How Claude Code priced the run's models, when it says."""
    usage = getattr(result, "model_usage", None)
    entries = list(usage.values()) if isinstance(usage, dict) else []
    bases = {e.get("costBasis") for e in entries if isinstance(e, dict)}
    if len(bases) > 1:
        return _MIXED
    basis = bases.pop() if bases else None
    return basis if isinstance(basis, str) else None


def turn_data(
    result: Any,
    *,
    stopped: bool,
    denials: int,
    cost: float | None,
    api_ms: int | None,
) -> dict[str, Any]:
    """``signal_data`` of a turn's ``turn_ended``; None where the result
    does not say. ``stopped``: Flightdeck stopped the run. ``cost`` and
    ``api_ms`` are the turn's shares of the running totals, ``cost`` only
    for a metered run."""
    reason = getattr(result, "terminal_reason", None)
    interrupted = reason in ABORTED_REASONS or (stopped and reason == _HOOK_STOPPED)
    origin = getattr(result, "origin", None)
    trigger = origin.get("kind") if isinstance(origin, dict) else None
    data = {
        "outcome": _INTERRUPTED if interrupted else getattr(result, "subtype", None),
        "is_error": bool(getattr(result, "is_error", False)),
        "terminal_reason": reason,
        "stop_reason": getattr(result, "stop_reason", None),
        "api_error_status": getattr(result, "api_error_status", None),
        "model_turns": getattr(result, "num_turns", None),
        "duration_ms": getattr(result, "duration_ms", None),
        "duration_api_ms": api_ms,
        "permission_denials": denials,
        "trigger": None if trigger == _HUMAN else trigger,
    }
    if cost is not None:
        data.update(cost_reported=cost, cost_source="agent", cost_basis=_cost_basis(result))
    return data


def _error_type(code: str | None, status: int | None, text: str) -> ErrorType:
    # Claude Code calls an overloaded API a server_error.
    if status == _HTTP_OVERLOADED:
        return ErrorType.OVERLOADED
    for opening, error_type in _OPENING_TO_TYPE:
        if opening.match(text.lstrip()):
            return error_type
    if code:
        return CODE_TO_TYPE.get(code, ErrorType.OTHER)
    base = _STATUS_TO_TYPE.get(status or 0, ErrorType.OTHER)
    if status in _HTTP_SERVER_ERRORS:
        base = ErrorType.API_ERROR
    return _override_from_status_and_code(base, status, None)


def api_error(result: Any, code: str | None, *, capture_prompts: bool) -> dict[str, Any] | None:
    """``error`` of the ``llm_error`` for a turn a failed model call
    ended; None for any other turn. ``code`` is the ``error`` value of the
    message Claude Code closed the turn with, when it reported one."""
    status = getattr(result, "api_error_status", None)
    if not isinstance(status, int) or status not in _HTTP_STATUSES:
        status = None
    if not getattr(result, "is_error", False) or not (
        status or code or getattr(result, "terminal_reason", None) == _API_ERROR
    ):
        return None
    text = getattr(result, "result", None)
    text = text if isinstance(text, str) else ""
    message = f"Claude Code API error: {code or (f'HTTP {status}' if status else 'unknown')}"
    line = " ".join(earlier_ones_taken_out_of(text).split()) if capture_prompts else ""
    if line:
        if len(line) > _ERROR_MESSAGE_MAX_LEN:
            line = f"{line[: _ERROR_MESSAGE_MAX_LEN - 3]}..."
        message = f"{message}: {line}"
    error_type = _error_type(code, status, text)
    return ErrorClassification(
        error_type=error_type,
        provider="anthropic",
        http_status=status,
        provider_error_code=code,
        error_message=message,
        request_id=None,
        retry_after=None,
        is_retryable=_RETRYABLE.get(error_type, False),
    ).to_payload()
