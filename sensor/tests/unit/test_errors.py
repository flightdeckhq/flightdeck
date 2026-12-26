"""Unit tests for the error-classification taxonomy.

The classifier walks class name → taxonomy with HTTP status + provider error
code overrides. These tests pin every taxonomy mapping so a future SDK
version that renames an exception (or adds a new one) surfaces as a
concrete test failure rather than silent drift to ``error_type="other"``.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import pytest

from flightdeck_sensor.core.errors import (
    _MESSAGE_HINT_MAX_CHARS,
    NON_SUCCESS_STOP_REASONS,
    OTEL_ERROR_TYPE,
    REQUEST_ID_MAX_LEN,
    STOP_REASON_HTTP_STATUS,
    ErrorPayload,
    ErrorType,
    classify_exception,
    classify_failure_code,
    classify_stop_reason,
    is_timeout_code,
)

# ---------------------------------------------------------------------------
# Synthetic exception factory. We do NOT import provider SDKs here so the
# test suite stays runnable with any subset of extras installed. The
# classifier walks ``type(exc).__name__`` + ``__module__`` so spoofing them
# is enough to cover every real path.
# ---------------------------------------------------------------------------


def _mk(
    cls_name: str,
    *,
    module: str = "anthropic",
    status: int | None = None,
    code: str | None = None,
    body: dict[str, Any] | None = None,
    request_id: str | None = None,
    headers: dict[str, str] | None = None,
    message: str = "",
) -> Exception:
    attrs: dict[str, Any] = {}
    if status is not None:
        attrs["status_code"] = status
    if code is not None:
        attrs["code"] = code
    if body is not None:
        attrs["body"] = body
    if request_id is not None:
        attrs["request_id"] = request_id
    if headers is not None:

        class _Resp:
            pass

        resp = _Resp()
        resp.status_code = status  # type: ignore[attr-defined]
        resp.headers = headers  # type: ignore[attr-defined]
        attrs["response"] = resp
    cls = type(cls_name, (Exception,), {"__module__": module})
    exc = cls(message)
    for k, v in attrs.items():
        setattr(exc, k, v)
    return exc  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Straight class-name → taxonomy mappings
# ---------------------------------------------------------------------------


def test_rate_limit_error_maps_to_rate_limit() -> None:
    exc = _mk("RateLimitError", status=429)
    c = classify_exception(exc)
    assert c.error_type is ErrorType.RATE_LIMIT
    assert c.http_status == 429
    assert c.is_retryable is True


def test_authentication_error_maps_to_authentication() -> None:
    c = classify_exception(_mk("AuthenticationError", status=401))
    assert c.error_type is ErrorType.AUTHENTICATION
    assert c.is_retryable is False


def test_permission_denied_error_maps_to_permission() -> None:
    # OpenAI names it PermissionDeniedError; anthropic uses PermissionError.
    # Both should resolve to the same taxonomy entry.
    assert (
        classify_exception(_mk("PermissionDeniedError", module="openai", status=403)).error_type
        is ErrorType.PERMISSION
    )
    assert (
        classify_exception(_mk("PermissionError", module="anthropic", status=403)).error_type
        is ErrorType.PERMISSION
    )


def test_not_found_error_maps_to_not_found() -> None:
    c = classify_exception(_mk("NotFoundError", status=404))
    assert c.error_type is ErrorType.NOT_FOUND


def test_bad_request_error_maps_to_invalid_request() -> None:
    c = classify_exception(_mk("BadRequestError", status=400))
    assert c.error_type is ErrorType.INVALID_REQUEST


def test_timeout_maps_to_timeout_and_is_retryable() -> None:
    c = classify_exception(_mk("APITimeoutError"))
    assert c.error_type is ErrorType.TIMEOUT
    assert c.is_retryable is True


def test_internal_server_error_maps_to_api_error() -> None:
    c = classify_exception(_mk("InternalServerError", status=500))
    assert c.error_type is ErrorType.API_ERROR
    assert c.is_retryable is True


def test_service_unavailable_maps_to_overloaded() -> None:
    # anthropic 503 commonly surfaces as ServiceUnavailableError.
    c = classify_exception(_mk("ServiceUnavailableError", status=503))
    assert c.error_type is ErrorType.OVERLOADED
    assert c.is_retryable is True


# ---------------------------------------------------------------------------
# HTTP status + code overrides
# ---------------------------------------------------------------------------


def test_429_with_quota_code_upgrades_to_quota_exceeded() -> None:
    exc = _mk("RateLimitError", status=429, code="billing_quota_exceeded")
    c = classify_exception(exc)
    assert c.error_type is ErrorType.QUOTA_EXCEEDED
    # Quota is NOT retryable -- the caller hit a billing cap, not a
    # short-term-rate limit.
    assert c.is_retryable is False


def test_400_with_context_length_code_upgrades_to_context_overflow() -> None:
    exc = _mk("BadRequestError", status=400, code="context_length_exceeded")
    c = classify_exception(exc)
    assert c.error_type is ErrorType.CONTEXT_OVERFLOW
    assert c.is_retryable is False


def test_400_with_content_filter_code_upgrades_to_content_filter() -> None:
    exc = _mk("BadRequestError", status=400, code="content_filter_violation")
    c = classify_exception(exc)
    assert c.error_type is ErrorType.CONTENT_FILTER


def test_529_maps_to_overloaded_regardless_of_class() -> None:
    # Anthropic's 529 "Overloaded" commonly surfaces as APIStatusError.
    c = classify_exception(_mk("APIStatusError", status=529))
    assert c.error_type is ErrorType.OVERLOADED
    assert c.is_retryable is True


def test_413_maps_to_request_too_large() -> None:
    c = classify_exception(_mk("APIStatusError", status=413))
    assert c.error_type is ErrorType.REQUEST_TOO_LARGE


# ---------------------------------------------------------------------------
# Mid-stream error override
# ---------------------------------------------------------------------------


def test_is_stream_error_flag_forces_stream_error_type() -> None:
    # Even an explicit RateLimitError becomes stream_error when the caller
    # flags the classification as mid-stream. The dashboard treats this as
    # a distinct failure mode.
    c = classify_exception(_mk("RateLimitError", status=429), is_stream_error=True)
    assert c.error_type is ErrorType.STREAM_ERROR


# ---------------------------------------------------------------------------
# Fallback and robustness
# ---------------------------------------------------------------------------


def test_unknown_exception_falls_through_to_other() -> None:
    c = classify_exception(_mk("WeirdUnknownException", module="some.vendor"))
    assert c.error_type is ErrorType.OTHER
    assert c.is_retryable is False


def test_classifier_never_raises_on_garbage_exception() -> None:
    class Busted:
        def __getattr__(self, _name: str) -> Any:
            raise RuntimeError("detonate")

    # Should not raise; should produce an ``other`` classification.
    # We have to construct via _mk() for __module__, so bolt Busted's
    # __getattr__ on after.
    exc = _mk("APIError", status=500)
    object.__setattr__(
        exc, "__getattr__", lambda _: (_ for _ in ()).throw(RuntimeError("detonate"))
    )
    c = classify_exception(exc)
    assert c.error_type in {ErrorType.API_ERROR, ErrorType.OTHER}


# ---------------------------------------------------------------------------
# Extraction of auxiliary fields
# ---------------------------------------------------------------------------


def test_extracts_request_id_from_attribute() -> None:
    exc = _mk("APIError", status=500, request_id="req_abc123")
    c = classify_exception(exc)
    assert c.request_id == "req_abc123"


def test_extracts_request_id_from_response_headers() -> None:
    exc = _mk("APIError", status=500, headers={"x-request-id": "req_from_header"})
    c = classify_exception(exc)
    assert c.request_id == "req_from_header"


def test_extracts_retry_after_header() -> None:
    exc = _mk("RateLimitError", status=429, headers={"retry-after": "30"})
    c = classify_exception(exc)
    assert c.retry_after == 30.0


def test_extracts_provider_error_code_from_body_error_dict() -> None:
    # OpenAI / Anthropic stash structured body on the exception.
    exc = _mk("BadRequestError", status=400, body={"error": {"code": "context_length_exceeded"}})
    c = classify_exception(exc)
    assert c.provider_error_code == "context_length_exceeded"
    assert c.error_type is ErrorType.CONTEXT_OVERFLOW


def test_provider_inferred_from_module_name() -> None:
    assert (
        classify_exception(_mk("APIError", module="anthropic.errors", status=500)).provider
        == "anthropic"
    )
    assert (
        classify_exception(_mk("APIError", module="openai._exceptions", status=500)).provider
        == "openai"
    )
    assert (
        classify_exception(_mk("APIError", module="litellm.exceptions", status=500)).provider
        == "litellm"
    )


def test_provider_hint_overrides_module_inference() -> None:
    # Wrapping layers (e.g. litellm re-raising an Anthropic error) can
    # mis-attribute the provider. The hint gives callers an override.
    exc = _mk("APIError", module="anthropic", status=500)
    c = classify_exception(exc, provider_hint="litellm")
    assert c.provider == "litellm"


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_error_message_includes_class_name_and_clip() -> None:
    """When capture_prompts=True, error_message includes the
    exception's str() (clipped). With capture_prompts=False (the
    default), see test_classify_capture_off_omits_provider_message_text
    below — class name only."""
    big = "x" * 500
    c = classify_exception(
        _mk("APIError", status=500, message=big),
        capture_prompts=True,
    )
    assert c.error_message.startswith("APIError:")
    # Clipped to 200-char summary + ellipsis.
    assert len(c.error_message) <= 210


def test_error_message_replaces_newlines_for_single_line_render() -> None:
    c = classify_exception(
        _mk("APIError", status=500, message="line1\nline2\r\nline3"),
        capture_prompts=True,
    )
    assert "\n" not in c.error_message
    assert "\r" not in c.error_message


# ---------------------------------------------------------------------------
# Wire-shape + OTel mapping
# ---------------------------------------------------------------------------


def test_to_payload_carries_all_taxonomy_fields() -> None:
    exc = _mk(
        "RateLimitError",
        module="openai",
        status=429,
        code="rate_limit_exceeded",
        request_id="req_1",
        headers={"retry-after": "5"},
        message="slow down",
    )
    # capture_prompts=True so the provider's str(exc) lands in
    # error_message; this test verifies the wire-shape fields including
    # the message-content path. See
    # test_classify_capture_off_omits_provider_message_text for the
    # capture-off behaviour.
    payload = classify_exception(exc, capture_prompts=True).to_payload()
    assert payload["error_type"] == "rate_limit"
    assert payload["provider"] == "openai"
    assert payload["http_status"] == 429
    assert payload["provider_error_code"] == "rate_limit_exceeded"
    assert payload["request_id"] == "req_1"
    assert payload["retry_after"] == 5.0
    assert payload["is_retryable"] is True
    assert "slow down" in payload["error_message"]


def test_otel_mapping_covers_every_taxonomy_entry() -> None:
    # Regression guard: every ErrorType must have an OTel counterpart so the
    # future exporter never hits a KeyError.
    for et in ErrorType:
        assert et in OTEL_ERROR_TYPE, f"OTel mapping missing for {et!r}"


# ---------------------------------------------------------------------------
# ErrorPayload wrapper (mid-stream partial tokens + abort reason)
# ---------------------------------------------------------------------------


def test_error_payload_adds_partial_tokens_and_abort_reason() -> None:
    c = classify_exception(_mk("APIError", status=500), is_stream_error=True)
    wrapped = ErrorPayload(
        classification=c,
        partial_tokens_input=120,
        partial_tokens_output=37,
        abort_reason="error_mid_stream",
    )
    out = wrapped.to_payload()
    assert out["error_type"] == "stream_error"
    assert out["partial_tokens_input"] == 120
    assert out["partial_tokens_output"] == 37
    assert out["abort_reason"] == "error_mid_stream"


def test_error_payload_omits_optional_fields_when_none() -> None:
    c = classify_exception(_mk("APIError", status=500))
    out = ErrorPayload(classification=c).to_payload()
    assert "partial_tokens_input" not in out
    assert "partial_tokens_output" not in out
    assert "abort_reason" not in out


# ---------------------------------------------------------------------------
# ErrorClassification is hashable/frozen so downstream code can cache it
# if needed (e.g. deduplicating repeated emissions).
# ---------------------------------------------------------------------------


def test_error_classification_is_frozen() -> None:
    c = classify_exception(_mk("APIError", status=500))
    try:
        c.error_type = ErrorType.OTHER  # type: ignore[misc]
    except Exception:
        return
    raise AssertionError("ErrorClassification should be frozen")


# ---------------------------------------------------------------------------
# Regression — Rule 18 leak via _redacted_message
# ---------------------------------------------------------------------------
#
# Provider exceptions (notably content_filter rejections) echo the
# offending prompt fragment in their str() representation. Including
# str(exc) verbatim regardless of capture_prompts would leak them, so
# classify_exception accepts capture_prompts and
# threads it through so capture-off returns class-name only.


def test_classify_capture_off_omits_provider_message_text() -> None:
    """capture_prompts=False MUST NOT include str(exc) in
    error_message. Provider content_filter exceptions echo the
    offending prompt fragment in their string; that fragment is
    user-prompt content that capture-off must not forward.
    """
    sensitive = (
        "BadRequestError: Your prompt contains text that is not "
        "allowed: 'how to do something sensitive that should never "
        "land in the events table'"
    )
    exc = _mk("BadRequestError", module="openai", status=400, message=sensitive)
    c = classify_exception(exc, capture_prompts=False)
    # Class name only. No prompt fragment.
    assert c.error_message == "BadRequestError"
    assert "sensitive" not in c.error_message
    assert "prompt" not in c.error_message


def test_classify_capture_on_includes_clipped_provider_message() -> None:
    """When capture_prompts=True, error_message includes the
    exception's clipped str repr — same redaction rule as chat
    content."""
    exc = _mk(
        "RateLimitError",
        module="anthropic",
        status=429,
        message="rate limit exceeded; retry-after 30s",
    )
    c = classify_exception(exc, capture_prompts=True)
    assert c.error_message.startswith("RateLimitError: ")
    assert "rate limit" in c.error_message


def test_classify_capture_on_clips_message_to_max_length() -> None:
    """Long provider strings clip at _ERROR_MESSAGE_MAX_LEN (200)
    with a trailing ellipsis so the dashboard renders inline and a
    runaway message can't bloat the events row."""
    long = "x" * 1000
    exc = _mk("APIError", status=500, message=long)
    c = classify_exception(exc, capture_prompts=True)
    assert len(c.error_message) <= 200 + len("APIError: ")
    assert c.error_message.endswith("...")


def test_classify_capture_off_default_value() -> None:
    """capture_prompts defaults to False so a caller that forgets to
    pass the flag gets safe (capture-off) behaviour, not the leaky
    default."""
    exc = _mk("BadRequestError", module="openai", status=400, message="prompt content")
    c = classify_exception(exc)  # no capture_prompts argument
    assert c.error_message == "BadRequestError"


# ---------------------------------------------------------------------------
# Anthropic SDK classes and account-level failures
# ---------------------------------------------------------------------------
#
# The SDK declares DeadlineExceededError (504), OverloadedError (529) and
# RequestTooLargeError (413) but its status mapping only raises the last
# two; a real 504 arrives as InternalServerError(status_code=504) and a
# 402 billing_error as a bare APIStatusError. Spend limits hide under the
# generic error type of their status, so the message is the signal.


def test_deadline_exceeded_class_maps_to_timeout() -> None:
    c = classify_exception(_mk("DeadlineExceededError", status=504))
    assert c.error_type is ErrorType.TIMEOUT
    assert c.is_retryable is True


def test_504_maps_to_timeout_whatever_the_class() -> None:
    # The SDK folds 504 into InternalServerError; the status decides.
    c = classify_exception(_mk("InternalServerError", status=504, code="api_error"))
    assert c.error_type is ErrorType.TIMEOUT
    assert c.http_status == 504


def test_overloaded_and_request_too_large_classes_map_without_status() -> None:
    assert classify_exception(_mk("OverloadedError")).error_type is ErrorType.OVERLOADED
    assert classify_exception(_mk("RequestTooLargeError")).error_type is ErrorType.REQUEST_TOO_LARGE


def test_402_billing_error_maps_to_quota_exceeded_and_is_terminal() -> None:
    exc = _mk("APIStatusError", status=402, code="billing_error", message="billing problem")
    c = classify_exception(exc)
    assert c.error_type is ErrorType.QUOTA_EXCEEDED
    assert c.http_status == 402
    assert c.provider_error_code == "billing_error"
    assert c.is_retryable is False


def test_429_spend_cap_message_upgrades_rate_limit_to_quota_exceeded() -> None:
    exc = _mk(
        "RateLimitError",
        status=429,
        code="rate_limit_error",
        message="Your organization has reached its monthly spend limit.",
    )
    c = classify_exception(exc)
    assert c.error_type is ErrorType.QUOTA_EXCEEDED
    assert c.is_retryable is False


def test_429_plain_rate_limit_message_stays_rate_limit() -> None:
    exc = _mk(
        "RateLimitError",
        status=429,
        code="rate_limit_error",
        message="This request would exceed your organization's rate limit of 50 requests/min.",
    )
    c = classify_exception(exc)
    assert c.error_type is ErrorType.RATE_LIMIT
    assert c.is_retryable is True


def test_400_user_spend_limit_message_upgrades_to_quota_exceeded() -> None:
    exc = _mk(
        "BadRequestError",
        status=400,
        code="invalid_request_error",
        message="This user has reached its spend limit for the current period.",
    )
    assert classify_exception(exc).error_type is ErrorType.QUOTA_EXCEEDED


def test_400_credit_balance_message_upgrades_to_quota_exceeded() -> None:
    exc = _mk(
        "BadRequestError",
        status=400,
        code="invalid_request_error",
        message="Your credit balance is too low to access the Anthropic API.",
    )
    assert classify_exception(exc).error_type is ErrorType.QUOTA_EXCEEDED


def test_400_plain_invalid_request_message_stays_invalid_request() -> None:
    exc = _mk(
        "BadRequestError",
        status=400,
        code="invalid_request_error",
        message='messages: roles must alternate between "user" and "assistant"',
    )
    assert classify_exception(exc).error_type is ErrorType.INVALID_REQUEST


def test_billing_message_is_read_from_body_error_message() -> None:
    # Real SDK exceptions carry the API's message in body.error.message.
    exc = _mk(
        "RateLimitError",
        status=429,
        body={"error": {"type": "rate_limit_error", "message": "Spend cap reached"}},
    )
    c = classify_exception(exc)
    assert c.error_type is ErrorType.QUOTA_EXCEEDED
    assert c.provider_error_code == "rate_limit_error"


def test_billing_message_never_lands_in_error_message_when_capture_off() -> None:
    exc = _mk(
        "BadRequestError",
        status=400,
        message="Your credit balance is too low to access the Anthropic API.",
    )
    c = classify_exception(exc)
    assert c.error_type is ErrorType.QUOTA_EXCEEDED
    assert c.error_message == "BadRequestError"


def test_real_anthropic_sdk_shapes_classify_by_status() -> None:
    """The installed SDK's own classes, built the way the client builds
    them (an httpx response, no network): a 504 wrapped in
    InternalServerError and a 402 in APIStatusError."""
    anthropic = pytest.importorskip("anthropic")
    httpx = pytest.importorskip("httpx")
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")

    resp_504 = httpx.Response(504, request=request, headers={"request-id": "req_504"})
    gateway = anthropic.InternalServerError("gateway timeout", response=resp_504, body=None)
    c = classify_exception(gateway)
    assert c.error_type is ErrorType.TIMEOUT
    assert c.provider == "anthropic"
    assert c.request_id == "req_504"

    body = {"type": "error", "error": {"type": "billing_error", "message": "Billing problem"}}
    resp_402 = httpx.Response(402, request=request)
    billing = anthropic.APIStatusError("billing problem", response=resp_402, body=body)
    c = classify_exception(billing)
    assert c.error_type is ErrorType.QUOTA_EXCEEDED
    assert c.provider_error_code == "billing_error"
    assert c.is_retryable is False

    # Declared in every SDK generation's _exceptions module; only the 1.x
    # line re-exports it at the package top level.
    sdk_exceptions = pytest.importorskip("anthropic._exceptions")
    deadline_cls = getattr(sdk_exceptions, "DeadlineExceededError", None)
    assert deadline_cls is not None, "SDK dropped DeadlineExceededError; update the classifier"
    deadline = deadline_cls("deadline", response=resp_504, body=None)
    assert classify_exception(deadline).error_type is ErrorType.TIMEOUT


# ---------------------------------------------------------------------------
# Non-success stop reasons on a 200 response
# ---------------------------------------------------------------------------


def test_refusal_stop_reason_classifies_as_content_filter() -> None:
    c = classify_stop_reason("refusal", provider="anthropic", request_id="req_r")
    assert c is not None
    assert c.error_type is ErrorType.CONTENT_FILTER
    assert c.http_status == STOP_REASON_HTTP_STATUS == 200
    assert c.provider == "anthropic"
    assert c.provider_error_code == "refusal"
    assert c.error_message == "stop_reason=refusal"
    assert c.request_id == "req_r"
    assert c.is_retryable is False


def test_context_window_exceeded_stop_reason_classifies_as_context_overflow() -> None:
    c = classify_stop_reason("model_context_window_exceeded", provider="anthropic")
    assert c is not None
    assert c.error_type is ErrorType.CONTEXT_OVERFLOW
    assert c.provider_error_code == "model_context_window_exceeded"
    assert c.is_retryable is False


@pytest.mark.parametrize(
    "reason", ["end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", None, 7, ""]
)
def test_success_and_malformed_stop_reasons_classify_as_nothing(reason: Any) -> None:
    assert classify_stop_reason(reason, provider="anthropic") is None


def test_non_success_stop_reasons_all_have_otel_mappings() -> None:
    for error_type in NON_SUCCESS_STOP_REASONS.values():
        assert error_type in OTEL_ERROR_TYPE


def test_stop_reason_payload_has_the_llm_error_wire_shape() -> None:
    c = classify_stop_reason("refusal", provider="anthropic")
    assert c is not None
    payload = c.to_payload()
    assert payload == {
        "error_type": "content_filter",
        "provider": "anthropic",
        "http_status": 200,
        "provider_error_code": "refusal",
        "error_message": "stop_reason=refusal",
        "request_id": None,
        "retry_after": None,
        "is_retryable": False,
    }


def test_content_filter_stop_reason_classifies_as_content_filter() -> None:
    # OpenAI chat and litellm finish_reason, and the reason of a Responses
    # call left incomplete by the content filter.
    c = classify_stop_reason("content_filter", provider="openai")
    assert c is not None
    assert c.error_type is ErrorType.CONTENT_FILTER
    assert c.provider == "openai"
    assert c.http_status == 200


@pytest.mark.parametrize("reason", ["length", "max_output_tokens", "max_tokens", "stop"])
def test_truncation_and_normal_finish_reasons_are_success(reason: str) -> None:
    assert classify_stop_reason(reason, provider="openai") is None


# ---------------------------------------------------------------------------
# Billing-phrase match: Anthropic only, phrases only, bounded, never stored
# ---------------------------------------------------------------------------


def test_billing_phrase_match_is_gated_to_anthropic() -> None:
    # The same spend-limit wording on another provider's 429 stays a
    # retryable rate limit: only Anthropic hides billing under 429 / 400.
    for module in ("openai", "litellm.exceptions", "some.vendor"):
        exc = _mk("RateLimitError", module=module, status=429, message="spend limit reached")
        c = classify_exception(exc)
        assert c.error_type is ErrorType.RATE_LIMIT, module
        assert c.is_retryable is True


def test_per_minute_quota_message_stays_rate_limit() -> None:
    # A litellm / Vertex per-minute quota is a genuine rate limit.
    exc = _mk(
        "RateLimitError",
        module="litellm.exceptions",
        status=429,
        message="Quota exceeded for online_prediction_requests_per_base_model per minute",
    )
    c = classify_exception(exc)
    assert c.error_type is ErrorType.RATE_LIMIT
    assert c.is_retryable is True
    # From Anthropic too: "quota" alone is not a billing phrase.
    exc = _mk("RateLimitError", status=429, message="Quota exceeded per minute")
    assert classify_exception(exc).error_type is ErrorType.RATE_LIMIT


def test_caller_identifiers_with_billing_words_stay_invalid_request() -> None:
    # A 400 echoes caller-supplied names back; single words must not match.
    for module in ("openai", "anthropic"):
        exc = _mk(
            "BadRequestError",
            module=module,
            status=400,
            code="invalid_request_error",
            message="tools[0].name 'get_billing_info' and schema 'monthly_report' are invalid",
        )
        assert classify_exception(exc).error_type is ErrorType.INVALID_REQUEST, module


def test_billing_phrase_is_not_read_outside_400_and_429() -> None:
    # A 500 whose message mentions a spend limit is still an api_error.
    exc = _mk("InternalServerError", status=500, message="spend limit service unavailable")
    assert classify_exception(exc).error_type is ErrorType.API_ERROR


def test_billing_phrase_match_is_capped_and_never_raises_on_hostile_messages() -> None:
    # A phrase past the cap is not seen: bounded work on a huge message.
    huge = "x" * (4 * 1024 * 1024) + " credit balance is too low"
    started = time.perf_counter()
    c = classify_exception(_mk("BadRequestError", status=400, message=huge))
    assert time.perf_counter() - started < 2.0
    assert c.error_type is ErrorType.INVALID_REQUEST
    # A phrase within the cap is seen.
    within = "y" * (_MESSAGE_HINT_MAX_CHARS - 40) + " credit balance is too low"
    c = classify_exception(_mk("BadRequestError", status=400, message=within))
    assert c.error_type is ErrorType.QUOTA_EXCEEDED

    # Non-string message attributes fall through to the class verdict.
    odd = _mk("BadRequestError", status=400)
    odd.message = 42  # type: ignore[attr-defined]
    odd.body = {"error": {"message": ["not", "a", "string"]}}  # type: ignore[attr-defined]
    assert classify_exception(odd).error_type is ErrorType.INVALID_REQUEST

    class _Raising(Exception):
        __module__ = "anthropic"

        @property
        def body(self) -> Any:
            raise RuntimeError("body detonates")

        @property
        def message(self) -> Any:
            raise RuntimeError("message detonates")

        def __str__(self) -> str:
            raise RuntimeError("str detonates")

    raising = _Raising()
    raising.status_code = 429  # type: ignore[attr-defined]
    c = classify_exception(raising)
    assert c.error_type is ErrorType.OTHER
    assert c.error_message == "_Raising"


def test_billing_message_text_lands_nowhere_when_capture_is_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel = "SENTINEL-BILLING-7f3a"
    exc = _mk(
        "BadRequestError",
        status=400,
        code="invalid_request_error",
        message=f"Your credit balance is too low ({sentinel}).",
    )
    with caplog.at_level(logging.DEBUG):
        c = classify_exception(exc)
    assert c.error_type is ErrorType.QUOTA_EXCEEDED
    wire = json.dumps(ErrorPayload(classification=c).to_payload())
    assert sentinel not in wire
    assert "credit balance" not in wire
    assert sentinel not in caplog.text


# ----- errors litellm raises in place of the provider's ------------------------


def _litellm_error(name: str, status: int | None, **attrs: Any) -> Exception:
    exc = _mk(name, module="litellm.exceptions", status=status)
    for key, value in attrs.items():
        setattr(exc, key, value)
    return exc


def _raised_while_handling(exc: Exception, handled: Exception) -> Exception:
    try:
        try:
            raise handled
        except Exception:
            raise exc  # noqa: B904 - litellm raises its own with no cause
    except Exception as caught:
        return caught


def test_a_404_is_not_found_whatever_class_it_came_in() -> None:
    c = classify_exception(_litellm_error("APIError", 404))
    assert (c.error_type, c.http_status, c.is_retryable) == (ErrorType.NOT_FOUND, 404, False)
    assert classify_exception(_mk("MaskedHTTPStatusError", status=404)).error_type is (
        ErrorType.NOT_FOUND
    )


def test_litellms_fallback_error_is_classified_as_the_error_it_carries() -> None:
    original = _litellm_error("RateLimitError", 429, request_id="req_1")
    exc = _litellm_error("MidStreamFallbackError", 503, original_exception=original)
    c = classify_exception(exc, provider_hint="litellm")
    assert (c.error_type, c.http_status, c.request_id) == (ErrorType.RATE_LIMIT, 429, "req_1")
    assert c.error_message == "MidStreamFallbackError"
    # Carrying none, it is itself.
    bare = _litellm_error("MidStreamFallbackError", 503, original_exception=None)
    assert classify_exception(bare).error_type is ErrorType.OTHER


@pytest.mark.parametrize(
    ("name", "status", "expected", "retryable"),
    [
        ("Timeout", 408, ErrorType.TIMEOUT, True),
        ("ContextWindowExceededError", 400, ErrorType.CONTEXT_OVERFLOW, False),
        ("ContentPolicyViolationError", 400, ErrorType.CONTENT_FILTER, False),
        ("UnsupportedParamsError", 400, ErrorType.INVALID_REQUEST, False),
    ],
)
def test_litellms_own_error_classes_have_their_type(
    name: str, status: int, expected: ErrorType, retryable: bool
) -> None:
    c = classify_exception(_litellm_error(name, status))
    assert (c.error_type, c.http_status, c.is_retryable) == (expected, status, retryable)


def test_a_404_litellm_raised_as_a_connection_error_is_not_found() -> None:
    handled = _mk("OllamaError", module="litellm.llms.ollama.common_utils", status=404)
    exc = _raised_while_handling(_litellm_error("APIConnectionError", 500), handled)
    c = classify_exception(exc)
    assert (c.error_type, c.http_status) == (ErrorType.NOT_FOUND, 404)
    assert c.error_message == "APIConnectionError"


@pytest.mark.parametrize(
    "handled",
    [
        _mk("OllamaError", module="litellm.llms.ollama.common_utils", status=503),
        _mk("LookupFailed", module="my_app", status=404),
    ],
    ids=["another status", "the application's own"],
)
def test_a_connection_error_raised_over_anything_else_stays_one(handled: Exception) -> None:
    exc = _raised_while_handling(_litellm_error("APIConnectionError", 500), handled)
    c = classify_exception(exc)
    assert (c.error_type, c.http_status) == (ErrorType.API_ERROR, 500)


def test_exception_request_id_is_capped_on_attribute_and_header_paths() -> None:
    """A hostile gateway can answer with a megabyte-long request id; the
    classifier keeps at most ``REQUEST_ID_MAX_LEN`` characters from either
    source so the error event stays under ingestion's body limit."""
    huge = "r" * 1_000_000
    from_attr = classify_exception(_mk("RateLimitError", status=429, request_id=huge))
    assert from_attr.request_id == "r" * REQUEST_ID_MAX_LEN
    from_header = classify_exception(
        _mk("RateLimitError", status=429, headers={"x-request-id": huge})
    )
    assert from_header.request_id == "r" * REQUEST_ID_MAX_LEN
    short = classify_exception(_mk("RateLimitError", status=429, request_id="req_abc"))
    assert short.request_id == "req_abc"


# ---------------------------------------------------------------------------
# Failure codes (Google's Interactions API): the same table for the body of an
# HTTP error, an error event of a stream and the errors of a failed answer.
# ---------------------------------------------------------------------------

_CODES: dict[ErrorType, tuple[str, ...]] = {
    ErrorType.AUTHENTICATION: ("authentication", "unauthenticated"),
    ErrorType.PERMISSION: ("permission_denied",),
    ErrorType.NOT_FOUND: ("not_found", "model_not_found"),
    ErrorType.RATE_LIMIT: ("rate_limit_exceeded", "too_many_requests", "resource_exhausted"),
    ErrorType.QUOTA_EXCEEDED: ("quota_exceeded", "payment_required"),
    ErrorType.OVERLOADED: ("service_unavailable", "unavailable"),
    ErrorType.TIMEOUT: ("deadline_exceeded", "gateway_timeout"),
    ErrorType.API_ERROR: ("api_error", "internal"),
    ErrorType.CONTENT_FILTER: (
        "safety",
        "recitation",
        "prohibited_content",
        "spii",
        "blocklist",
        "content_blocked",
        "image_safety",
        "image_prohibited_content",
        "image_recitation",
    ),
    ErrorType.INVALID_REQUEST: (
        "invalid_request",
        "invalid_argument",
        "failed_precondition",
        "out_of_range",
        "parameter_unknown",
        "already_exists",
        "aborted",
        "unimplemented",
    ),
}
_CODE_CASES = [(code, kind) for kind, codes in _CODES.items() for code in codes]
_GAOS_MODULE = "google.genai._gaos.errors.createinteraction"


@pytest.mark.parametrize(("code", "error_type"), _CODE_CASES)
def test_a_failure_code_gives_the_type_in_all_three_places(
    code: str, error_type: ErrorType
) -> None:
    # An HTTP error keeps its body as text, or parsed on the class the SDK
    # raises in its place. The status here is one no code maps by.
    body: dict[str, Any] = {"error": {"code": code, "message": "SECRET"}}
    generated = _mk("CreateInteractionClientError", module=_GAOS_MODULE, status=418)
    generated.body = json.dumps(body)  # type: ignore[attr-defined]
    public = _mk(
        "APIStatusError", module="google.genai._interactions_errors", status=418, body=body
    )
    for exc in (generated, public):
        c = classify_exception(exc)
        assert (c.error_type, c.provider_error_code) == (error_type, code)
        assert "SECRET" not in json.dumps(c.to_payload())
    # A failed answer names it as gRPC does, in upper case.
    failed = classify_failure_code(code.upper(), provider="google")
    assert (failed.error_type, failed.http_status) == (error_type, 200)
    assert failed.provider_error_code == code.upper()
    assert failed.is_retryable is classify_exception(generated).is_retryable
    # An event that fails a stream before anything else arrived.
    event = classify_failure_code(code, provider="google", http_status=None)
    assert (event.error_type, event.http_status) == (error_type, None)
    assert is_timeout_code(code) is (error_type is ErrorType.TIMEOUT)


def test_an_unknown_failure_code() -> None:
    c = classify_failure_code("brand_new", provider="google", request_id="req_1")
    assert c.to_payload() == {
        "error_type": "other",
        "provider": "google",
        "http_status": 200,
        "provider_error_code": "brand_new",
        "error_message": "error_code=brand_new",
        "request_id": "req_1",
        "retry_after": None,
        "is_retryable": False,
    }
    mid_stream = classify_failure_code("unavailable", provider="google", is_stream_error=True)
    assert (mid_stream.error_type, mid_stream.is_retryable) == (ErrorType.STREAM_ERROR, False)


@pytest.mark.parametrize(
    ("status", "error", "error_type"),
    [
        (
            429,
            {
                "code": "rate_limit_exceeded",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": "GenerateRequestsPerDayPerProject"}],
                    }
                ],
            },
            ErrorType.QUOTA_EXCEEDED,
        ),
        (
            400,
            {
                "code": "invalid_request",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "API_KEY_INVALID",
                    }
                ],
            },
            ErrorType.AUTHENTICATION,
        ),
        # A generateContent body: the code is the status, a number, and the
        # status name is not looked up in the table.
        (404, {"code": 404, "status": "RESOURCE_EXHAUSTED"}, ErrorType.NOT_FOUND),
        (503, {"code": "brand_new"}, ErrorType.OVERLOADED),
    ],
    ids=["daily quota", "rejected key", "number", "unknown code"],
)
def test_a_google_errors_details_come_first_and_its_status_last(
    status: int, error: dict[str, Any], error_type: ErrorType
) -> None:
    exc = _mk("APIError", module="google.genai.errors", status=status)
    exc.details = {"error": error}  # type: ignore[attr-defined]
    assert classify_exception(exc).error_type is error_type


@pytest.mark.parametrize("body", ["not json", "{broken", "[1]", "", None, 7])
def test_a_google_error_body_that_cannot_be_read_leaves_the_status(body: Any) -> None:
    exc = _mk("GenAiDefaultError", module=_GAOS_MODULE, status=503)
    exc.body = body  # type: ignore[attr-defined]
    c = classify_exception(exc)
    assert (c.error_type, c.provider_error_code) == (ErrorType.OVERLOADED, None)
