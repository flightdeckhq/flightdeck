"""Unit tests for what the result of a Claude Agent SDK turn says: how the
turn ended, and the error of a model call that ended it."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from flightdeck_sensor.interceptor.claude_agent_sdk_turn import (
    _OPENING_TO_TYPE,
    CODE_TO_TYPE,
    api_error,
    turn_data,
)

PLUGIN_TABLE = (
    Path(__file__).resolve().parents[3] / "plugin/hooks/scripts/claude_code/stop_failure.mjs"
)


def _data(*, stopped: bool = False, cost: float | None = None, **result: Any) -> dict[str, Any]:
    return turn_data(SimpleNamespace(**result), stopped=stopped, denials=0, cost=cost, api_ms=None)


@pytest.mark.parametrize(
    ("reason", "stopped", "outcome"),
    [
        ("aborted_streaming", False, "interrupted"),
        ("aborted_tools", False, "interrupted"),
        ("hook_stopped", True, "interrupted"),
        ("hook_stopped", False, "error_during_execution"),
        ("completed", True, "error_during_execution"),
        (None, False, "error_during_execution"),
    ],
)
def test_a_turn_someone_stopped_is_interrupted(
    reason: str | None, stopped: bool, outcome: str
) -> None:
    data = _data(subtype="error_during_execution", terminal_reason=reason, stopped=stopped)
    assert (data["outcome"], data["terminal_reason"]) == (outcome, reason)


@pytest.mark.parametrize(
    ("origin", "trigger"),
    [
        ({"kind": "task-notification", "producer": "session-task"}, "task-notification"),
        ({"kind": "human"}, None),
        (None, None),
    ],
)
def test_a_turn_no_person_started_says_what_did(origin: Any, trigger: str | None) -> None:
    assert _data(origin=origin)["trigger"] == trigger


@pytest.mark.parametrize(
    ("usage", "basis"),
    [
        ({"a": {"costBasis": "list"}, "b": {"costBasis": "list"}}, "list"),
        ({"a": {"costBasis": "list"}, "b": {"costBasis": "managed"}}, "mixed"),
        ({"a": {}}, None),
        (None, None),
    ],
)
def test_a_cost_says_what_it_is_based_on(usage: Any, basis: str | None) -> None:
    data = _data(model_usage=usage, cost=0.5)
    assert (data["cost_reported"], data["cost_source"], data["cost_basis"]) == (0.5, "agent", basis)
    assert "cost_source" not in _data(model_usage=usage)


def _error(
    code: str | None, status: Any, text: str = "", *, capture: bool = False, **fields: Any
) -> dict[str, Any] | None:
    result = SimpleNamespace(**{"is_error": True, "api_error_status": status, "result": text})
    vars(result).update(fields)
    return api_error(result, code, capture_prompts=capture)


@pytest.mark.parametrize(
    ("code", "status", "error_type", "retryable"),
    [
        # An overloaded API: Claude Code's value is the coarse one.
        ("server_error", 529, "overloaded", True),
        ("server_error", 500, "api_error", True),
        ("overloaded", None, "overloaded", True),
        ("rate_limit", 429, "rate_limit", True),
        ("authentication_failed", 401, "authentication", False),
        ("cloud_credential_error", None, "authentication", False),
        ("oauth_org_not_allowed", 403, "permission", False),
        ("account_on_hold", 403, "permission", False),
        ("billing_error", 400, "quota_exceeded", False),
        ("invalid_request", 400, "invalid_request", False),
        ("model_not_found", 404, "not_found", False),
        ("max_output_tokens", None, "other", False),
        ("unknown", None, "other", False),
        ("a_value_added_later", 500, "other", False),
        # Without a value the status decides.
        (None, 400, "invalid_request", False),
        (None, 401, "authentication", False),
        (None, 402, "quota_exceeded", False),
        (None, 403, "permission", False),
        (None, 404, "not_found", False),
        (None, 413, "request_too_large", False),
        (None, 429, "rate_limit", True),
        (None, 503, "api_error", True),
        (None, 504, "timeout", True),
        (None, 529, "overloaded", True),
        (None, 418, "other", False),
    ],
)
def test_an_error_is_typed_by_its_value_and_then_its_status(
    code: str | None, status: int | None, error_type: str, retryable: bool
) -> None:
    error = _error(code, status)
    assert error is not None
    assert (error["error_type"], error["is_retryable"]) == (error_type, retryable)
    assert (error["provider_error_code"], error["http_status"]) == (code, status)
    assert error["error_message"] == f"Claude Code API error: {code or f'HTTP {status}'}"


@pytest.mark.parametrize(
    ("text", "error_type"),
    [
        ("Prompt is too long", "context_overflow"),
        ("You've hit your weekly limit · resets 5pm", "quota_exceeded"),
        ("API Error: Usage credits required for 1M context", "quota_exceeded"),
        ("The model said: Prompt is too long", "rate_limit"),
    ],
)
def test_the_opening_of_claude_codes_message_says_more_than_its_value(
    text: str, error_type: str
) -> None:
    error = _error("rate_limit", 429, text)
    assert error is not None
    assert error["error_type"] == error_type
    assert text not in repr(error), "read, and not sent with capture off"


@pytest.mark.parametrize(
    ("code", "status", "fields", "is_api_error"),
    [
        (None, None, {"terminal_reason": "api_error"}, True),
        (None, None, {"terminal_reason": "max_turns"}, False),
        (None, "503", {}, False),
        (None, 7, {}, False),
        ("rate_limit", 429, {"is_error": False}, False),
    ],
)
def test_only_a_turn_a_model_call_ended_has_an_api_error(
    code: str | None, status: Any, fields: dict[str, Any], is_api_error: bool
) -> None:
    error = _error(code, status, **fields)
    assert (error is not None) is is_api_error
    if error is not None:
        assert error["error_message"] == "Claude Code API error: unknown"


def test_the_text_is_one_short_line_and_only_under_capture() -> None:
    for length, tail in ((200, "x" * 198), (201, "x" * 195 + "...")):
        error = _error("unknown", 500, "a\n" + "x" * (length - 2), capture=True)
        assert error is not None
        assert error["error_message"] == f"Claude Code API error: unknown: a {tail}"


def test_the_table_is_the_plugins() -> None:
    block = re.search(r"STOP_FAILURE_ERROR_TYPES = Object\.freeze\(\{(.*?)\}\)", _plugin(), re.S)
    assert block is not None
    assert dict(re.findall(r"(\w+): \"(\w+)\"", block[1])) == {
        code: error_type.value for code, error_type in CODE_TO_TYPE.items()
    }


def test_the_message_openings_are_the_plugins() -> None:
    block = re.search(r"MESSAGE_PREFIX_TYPES = \[\n(.*?)\n\];", _plugin(), re.S)
    assert block is not None
    # The plugin anchors its patterns; the sensor matches from the start.
    assert re.findall(r"\[/\^(.+)/i, \"(\w+)\"\]", block[1]) == [
        (opening.pattern, error_type.value) for opening, error_type in _OPENING_TO_TYPE
    ]


def _plugin() -> str:
    return PLUGIN_TABLE.read_text(encoding="utf-8")
