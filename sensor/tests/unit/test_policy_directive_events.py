"""Server-driven policy events and child session starts: the wire
contract, and what the events say.

The ingestion API rejects every ``policy_*`` event that lacks the shared
``policy_decision`` block (``policy_id``, ``scope``, ``decision`` and
``reason``, all non-empty strings), and it persists a session's capture
posture from the first ``session_start`` it sees for that session id.
These tests pin both contracts on the sensor side so a regression shows
up here instead of as a silent HTTP 400 in a live run.

A policy event that a server directive causes also has to be true: the
model the caller asked for, the policy's limit when the sensor knows it,
and no word about a limit when it does not.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from anthropic.types import Message

from flightdeck_sensor.core.exceptions import BudgetExceededError
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import Directive, DirectiveAction, SensorConfig
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.providers.anthropic import AnthropicProvider
from flightdeck_sensor.transport.client import CHILD_DIRECTIVES_FEATURE, ControlPlaneClient

_REQUIRED_DECISION_FIELDS = ("policy_id", "scope", "decision", "reason")
_POLICY_ID = "eda44fda-d00b-4b1a-923c-8f5f28cf6641"
_ASKED = "claude-sonnet-5-5"
_DEGRADED = "claude-haiku-4-5-20251001"
_FETCHED_POLICY = {
    "policy_id": _POLICY_ID,
    "matched_policy_scope": "flavor:test",
    "token_limit": 1000,
    "warn_at_pct": 1,
    "degrade_at_pct": 2,
    "degrade_to": _DEGRADED,
}


def _make_session(capture_prompts: bool = True) -> tuple[Session, MagicMock]:
    config = SensorConfig(
        server="http://localhost:9999",
        token="tok",
        agent_flavor="test",
        agent_type="production",
        quiet=True,
        capture_prompts=capture_prompts,
    )
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.return_value = (None, False)
    return Session(config=config, client=client), client


def _assert_clears_validator(payload: dict[str, Any], decision: str) -> None:
    block = payload["policy_decision"]
    for field in _REQUIRED_DECISION_FIELDS:
        assert isinstance(block[field], str) and block[field], field
    assert block["decision"] == decision


def test_the_required_fields_are_the_ones_ingestion_asks_for() -> None:
    """Of the block of a policy event, of a ``pre_call`` and of a
    ``post_call``: three lists in its validator."""
    validator = Path(__file__).resolve().parents[3] / "ingestion/internal/handlers/events.go"
    if not validator.is_file():
        pytest.skip("the ingestion sources are not beside the sensor's")
    asked = re.findall(r'range \[\]string\{("policy_id", "scope"[^}]*)\}', validator.read_text())
    wanted = ", ".join(f'"{name}"' for name in _REQUIRED_DECISION_FIELDS)
    assert asked == [wanted] * 3


def _assert_all_accepted(session: Session) -> None:
    """Ingestion refuses an event with an empty field in one of its decision
    blocks: a 400, and the event is lost with the tokens it carries."""
    for payload in _enqueued(session):
        blocks = [name for name in payload if name.startswith("policy_decision")]
        assert ("policy_decision" in blocks) is payload["event_type"].startswith("policy_")
        for name in blocks:
            for field in _REQUIRED_DECISION_FIELDS:
                value = payload[name][field]
                assert isinstance(value, str) and value, (payload["event_type"], name, field)


def _enqueued(session: Session) -> list[dict[str, Any]]:
    queue = session.event_queue
    assert isinstance(queue, MagicMock)
    return [call.args[0] for call in queue.enqueue.call_args_list]


def _call(session: Session, tokens: int) -> str:
    """One call for ``_ASKED``, answered by whichever model it was sent to:
    that model."""

    def answer(**request: Any) -> Message:
        body = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": request["model"],
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": tokens, "output_tokens": 0},
        }
        return Message.model_validate(body)

    ask = {"model": _ASKED, "messages": [], "max_tokens": 5}
    sent_to: str = base.call(answer, ask, session, AnthropicProvider()).model
    return sent_to


def _of_type(session: Session, event_type: str) -> dict[str, Any]:
    (payload,) = [p for p in _enqueued(session) if p["event_type"] == event_type]
    return payload


def test_a_degrade_directive_names_the_model_the_caller_asked_for() -> None:
    """The sensor's own check of the fetched policy can swap a call before
    the server's directive arrives, so the last call's model is already the
    one degraded to."""
    session, _ = _make_session()
    session.policy.update(_FETCHED_POLICY)
    session.event_queue = MagicMock()
    assert [_call(session, 28), _call(session, 12)] == [_ASKED, _DEGRADED]

    session._apply_directive(
        Directive(
            action=DirectiveAction.DEGRADE,
            reason="token_budget_degrade",
            payload={"degrade_to": _DEGRADED},
        )
    )

    degrade = _of_type(session, "policy_degrade")
    assert (degrade["from_model"], degrade["to_model"]) == (_ASKED, _DEGRADED)
    assert (degrade["tokens_used"], degrade["token_limit"]) == (40, 1000)
    assert degrade["threshold_pct"] == 2
    assert degrade["policy_decision"]["reason"] == (
        "Token usage 40/1000 (4%) crossed degrade threshold (2%, server policy); "
        f"model swapped {_ASKED} → {_DEGRADED}"
    )
    result = _of_type(session, "directive_result")["result"]
    assert (result["from_model"], result["to_model"]) == (_ASKED, _DEGRADED)


def test_a_degrade_directive_on_a_child_names_the_model_the_child_asked_for() -> None:
    """The run's own degrade had swapped the child's call before."""
    session, client = _make_session()
    client.server_features = frozenset({CHILD_DIRECTIVES_FEATURE})
    session.policy.set_degrade_model(_DEGRADED)
    session.event_queue = MagicMock()
    child = session.new_subagent_scope(
        child_session_id="4f4a4b9c-7c1e-4b6d-9d2a-0d2c3c8c9a01",
        child_agent_id="a2a8323c-1d86-5a5f-abaa-d2e7c376136c",
        child_agent_name="Researcher",
        agent_role="Researcher",
        carries_calls=True,
    )
    with session.pinned_scope(child):
        assert _call(session, 15) == _DEGRADED

    session._apply_directive(
        Directive(action=DirectiveAction.DEGRADE, reason="", payload={"degrade_to": "smaller"}),
        child,
    )

    degrade = _of_type(session, "policy_degrade")
    assert degrade["session_id"] == child.child_session_id
    assert (degrade["from_model"], degrade["to_model"]) == (_ASKED, "smaller")


def test_a_warn_directive_reports_the_fetched_policys_limit() -> None:
    session, _ = _make_session()
    session.policy.update(_FETCHED_POLICY)
    session.event_queue = MagicMock()
    _call(session, 15)

    session._apply_directive(Directive(action=DirectiveAction.WARN, reason="token_budget_warning"))

    warn = _of_type(session, "policy_warn")
    assert (warn["tokens_used"], warn["token_limit"], warn["threshold_pct"]) == (15, 1000, 1)
    assert warn["policy_decision"]["reason"] == (
        "Token usage 15/1000 (1%) crossed warn threshold (1%, server policy): token_budget_warning"
    )


@pytest.mark.parametrize("action", [DirectiveAction.WARN, DirectiveAction.DEGRADE])
def test_a_directive_of_a_policy_never_fetched_names_no_limit(action: DirectiveAction) -> None:
    """A policy created after the session started: the cache holds only
    its own default thresholds, which are not the policy's."""
    session, _ = _make_session()
    session.event_queue = MagicMock()
    _call(session, 15)

    session._apply_directive(
        Directive(action=action, reason="token_budget", payload={"degrade_to": _DEGRADED})
    )

    event = _of_type(session, f"policy_{action.value}")
    assert (event["tokens_used"], event["token_limit"], event["threshold_pct"]) == (15, None, None)
    reason = event["policy_decision"]["reason"]
    assert reason.startswith(f"Token usage 15 crossed the server's {action.value} threshold")
    assert "None" not in reason
    assert "%" not in reason


def test_a_directive_that_names_a_threshold_and_no_limit_reports_only_that() -> None:
    session, _ = _make_session()
    session.event_queue = MagicMock()
    _call(session, 15)

    session._apply_directive(
        Directive(
            action=DirectiveAction.WARN,
            reason="close",
            payload={"policy_id": _POLICY_ID, "policy_scope": "org", "threshold_pct": 80},
        )
    )

    warn = _of_type(session, "policy_warn")
    assert (warn["token_limit"], warn["threshold_pct"]) == (None, 80)
    assert warn["policy_decision"]["reason"] == (
        "Token usage 15 crossed warn threshold (80%, server policy): close"
    )


def test_server_warn_directive_carries_the_fetched_policy_identity() -> None:
    session, _ = _make_session()
    session.policy.policy_id = _POLICY_ID
    session.policy.matched_policy_scope = "flavor:test"
    session.event_queue = MagicMock()

    session._apply_directive(Directive(action=DirectiveAction.WARN, reason="token_budget_warning"))

    (payload,) = _enqueued(session)
    assert payload["event_type"] == "policy_warn"
    assert payload["source"] == "server"
    _assert_clears_validator(payload, "warn")
    assert payload["policy_decision"]["policy_id"] == _POLICY_ID
    assert payload["policy_decision"]["scope"] == "flavor:test"
    assert "token_budget_warning" in payload["policy_decision"]["reason"]
    assert payload["threshold_pct"] == session.policy.warn_at_pct


def test_server_warn_directive_names_the_server_when_no_policy_was_fetched() -> None:
    session, _ = _make_session()
    assert session.policy.policy_id is None
    session.event_queue = MagicMock()

    session._apply_directive(Directive(action=DirectiveAction.WARN, reason="token_budget_warning"))

    (payload,) = _enqueued(session)
    _assert_clears_validator(payload, "warn")
    assert payload["policy_decision"]["policy_id"] == "server"
    assert payload["policy_decision"]["scope"] == "server"


def test_server_degrade_directive_names_the_server_when_no_policy_was_fetched() -> None:
    session, _ = _make_session()
    session.event_queue = MagicMock()

    session._apply_directive(
        Directive(
            action=DirectiveAction.DEGRADE,
            reason="token_budget_degrade",
            payload={"degrade_to": "claude-haiku-4-5-20251001"},
        )
    )

    degrade = next(p for p in _enqueued(session) if p["event_type"] == "policy_degrade")
    _assert_clears_validator(degrade, "degrade")
    assert degrade["policy_decision"]["policy_id"] == "server"
    assert degrade["policy_decision"]["scope"] == "server"


@pytest.mark.parametrize("fetched", [False, True], ids=["none fetched", "another fetched"])
@pytest.mark.parametrize("named", [False, True], ids=["not named", "named"])
def test_the_calls_after_a_degrade_name_the_policy_the_degrade_came_from(
    named: bool, fetched: bool
) -> None:
    """The same as the ``policy_degrade``, also for a policy created after the
    session started, which the sensor never fetched."""
    session, _ = _make_session()
    if fetched:
        session.policy.update({**_FETCHED_POLICY, "token_limit": 1_000_000})
    session.event_queue = MagicMock()
    names = {"policy_id": "11111111-2222-4333-8444-555555555555", "policy_scope": "org"}
    session._apply_directive(
        Directive(
            action=DirectiveAction.DEGRADE,
            reason="token_budget_degrade",
            payload={"degrade_to": _DEGRADED, **(names if named else {})},
        )
    )
    assert [_call(session, 10), _call(session, 10)] == [_DEGRADED] * 2

    _assert_all_accepted(session)
    expected = ("server", "server")
    if fetched:
        expected = (_POLICY_ID, "flavor:test")
    if named:
        expected = (names["policy_id"], names["policy_scope"])
    decisions = [_of_type(session, "policy_degrade")["policy_decision"]] + [
        p["policy_decision_pre"] for p in _enqueued(session) if p["event_type"] == "pre_call"
    ]
    assert [(d["policy_id"], d["scope"], d["decision"]) for d in decisions] == [
        (*expected, "degrade")
    ] * 3


@pytest.mark.parametrize(
    ("used", "then", "decided"),
    [
        (850, 0, {"pre_call": "warn", "policy_warn": "warn"}),
        (950, 0, {"pre_call": "degrade"}),
        (1000, 0, {"pre_call": "block", "policy_block": "block"}),
        (0, 850, {"post_call": "warn"}),
        (0, 1200, {"post_call": "block"}),
    ],
    ids=["warns", "degrades", "blocks", "warns after the call", "blocks after the call"],
)
def test_a_limit_a_policy_update_set_names_the_server_when_no_policy_was_fetched(
    used: int, then: int, decided: dict[str, str]
) -> None:
    """A ``policy_update`` carries the thresholds and no id."""
    session, _ = _make_session()
    session.event_queue = MagicMock()
    if used:
        _call(session, used)
    session.event_queue = MagicMock()
    session._apply_directive(
        Directive(
            action=DirectiveAction.POLICY_UPDATE,
            reason="policy changed",
            payload={"token_limit": 1000, "degrade_to": _DEGRADED},
        )
    )
    if "policy_block" in decided:
        with pytest.raises(BudgetExceededError):
            _call(session, then)
    else:
        _call(session, then)

    _assert_all_accepted(session)
    blocks = {
        p["event_type"]: block
        for p in _enqueued(session)
        for name, block in p.items()
        if name.startswith("policy_decision")
    }
    assert {kind: block["decision"] for kind, block in blocks.items()} == decided
    assert {(b["policy_id"], b["scope"]) for b in blocks.values()} == {("server", "server")}


def test_child_session_start_carries_the_parent_capture_posture() -> None:
    for capture in (True, False):
        session, client = _make_session(capture_prompts=capture)
        session.emit_subagent_session_start(
            child_session_id="4f4a4b9c-7c1e-4b6d-9d2a-0d2c3c8c9a01",
            child_agent_id="a2a8323c-1d86-5a5f-abaa-d2e7c376136c",
            child_agent_name="Researcher",
            agent_role="Researcher",
            incoming_message=None,
        )
        (payload,), _ = client.post_event.call_args
        assert payload["event_type"] == "session_start"
        assert payload["parent_session_id"] == session.config.session_id
        assert payload["capture_prompts"] is capture
