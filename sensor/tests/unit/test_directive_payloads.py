"""A directive whose payload has a field of the wrong type is refused where it
arrives: as a whole, with one warning that quotes none of it, and what was in
force stays. The policy check compares these values before every model call.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from flightdeck_sensor.core.exceptions import BudgetExceededError
from flightdeck_sensor.core.policy import PolicyCache
from flightdeck_sensor.interceptor import base
from flightdeck_sensor.providers.openai import OpenAIProvider
from flightdeck_sensor.transport.client import ControlPlaneClient
from tests.unit.test_fault_log_lines import without_place
from tests.unit.test_one_shot_iterables import OPENAI_MODEL, _events, _session
from tests.unit.test_report_faults import _answer

if TYPE_CHECKING:
    from flightdeck_sensor.core.session import Session
    from flightdeck_sensor.core.types import Directive

# In a payload, which can hold what an operator wrote.
SECRET = "SECRET-IN-THE-PAYLOAD-4e1b"

# The policy in force before a directive arrives.
IN_FORCE = {"token_limit": 1_000, "warn_at_pct": 70, "degrade_at_pct": 80, "block_at_pct": 90}

arrivals = pytest.mark.parametrize("arrives_on", ["an event", "a heartbeat"])


def _arriving(mock_control_plane: Any, arrives_on: str, **directive: Any) -> Directive | None:
    """The directive as the client hands it on, or None for one it refused."""
    mock_control_plane["set_response"]({"status": "ok", "directive": directive})
    client = ControlPlaneClient(mock_control_plane["url"], "tok")
    if arrives_on == "a heartbeat":
        return client.post_heartbeat("s")
    return client.post_event({"event_type": "post_call", "session_id": "s"})[0]


def _with_policy() -> Session:
    session = _session(capture=False)
    session.policy = PolicyCache(**IN_FORCE)  # type: ignore[arg-type]
    return session


def _policy_of(session: Session) -> dict[str, Any]:
    return {name: getattr(session.policy, name) for name in (*IN_FORCE, "degrade_to")}


def _models_called(session: Session) -> list[str]:
    """The model a call goes out to, now."""
    sent: list[str] = []

    def real_fn(**kwargs: Any) -> Any:
        sent.append(kwargs["model"])
        return _answer()

    base.call(real_fn, {"model": OPENAI_MODEL, "messages": []}, session, OpenAIProvider())
    return sent


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    assert SECRET not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


WRONG = {
    "text for a number": {"token_limit": "100"},
    "text that is no number": {"token_limit": SECRET},
    "a fraction": {"token_limit": 99.5},
    "a boolean": {"token_limit": True},
    "a list": {"block_at_pct": [SECRET]},
    "a threshold as text": {"warn_at_pct": "80"},
    "a number for a model": {"degrade_to": 5},
    "one wrong field among right ones": {
        "token_limit": 5,
        "block_at_pct": 1,
        "degrade_at_pct": "x",
    },
}


@arrivals
@pytest.mark.parametrize("payload", WRONG.values(), ids=WRONG)
def test_a_policy_update_with_a_wrong_type_is_refused_as_a_whole(
    mock_control_plane: Any,
    caplog: pytest.LogCaptureFixture,
    arrives_on: str,
    payload: dict[str, Any],
) -> None:
    session = _with_policy()
    before = _policy_of(session)
    sent = {**payload, "note": SECRET}
    directive = _arriving(mock_control_plane, arrives_on, action="policy_update", payload=sent)
    if directive is not None:
        session._apply_directive(directive)
    assert _policy_of(session) == before
    assert _models_called(session) == [OPENAI_MODEL]
    session._tokens_used = 900
    with pytest.raises(BudgetExceededError):
        _models_called(session)
    (warning,) = _warnings(caplog)
    assert without_place(warning) == (
        "Failed to read a policy_update directive; it is refused, and what was in force stays "
        "(ValidationError)"
    )


@arrivals
def test_a_policy_update_with_the_right_types_applies(
    mock_control_plane: Any, caplog: pytest.LogCaptureFixture, arrives_on: str
) -> None:
    session = _with_policy()
    payload = {"token_limit": 50, "block_at_pct": 100, "degrade_to": "small", "note": SECRET}
    directive = _arriving(mock_control_plane, arrives_on, action="policy_update", payload=payload)
    assert directive is not None
    session._apply_directive(directive)
    assert _policy_of(session) == {
        **IN_FORCE,
        "token_limit": 50,
        "block_at_pct": 100,
        "degrade_to": "small",
    }
    session._tokens_used = 50
    with pytest.raises(BudgetExceededError):
        _models_called(session)
    assert _warnings(caplog) == []


def test_a_null_takes_the_limit_away_and_leaves_a_threshold(mock_control_plane: Any) -> None:
    """A policy without a threshold of its own has null there: the check still
    has one to compare with."""
    session = _with_policy()
    nulls = {"warn_at_pct": None, "degrade_at_pct": None, "block_at_pct": None}
    directive = _arriving(
        mock_control_plane, "an event", action="policy_update", payload={"token_limit": 10, **nulls}
    )
    assert directive is not None
    session._apply_directive(directive)
    assert _policy_of(session) == {**IN_FORCE, "token_limit": 10, "degrade_to": None}
    assert _models_called(session) == [OPENAI_MODEL]
    directive = _arriving(
        mock_control_plane, "an event", action="policy_update", payload={"token_limit": None}
    )
    assert directive is not None
    session._apply_directive(directive)
    session._tokens_used = 10_000
    assert _models_called(session) == [OPENAI_MODEL]


@arrivals
@pytest.mark.parametrize("model", [5, ["small"], {"model": SECRET}, True], ids=str)
def test_a_degrade_to_what_is_no_model_name_is_refused(
    mock_control_plane: Any, caplog: pytest.LogCaptureFixture, arrives_on: str, model: Any
) -> None:
    session = _with_policy()
    directive = _arriving(
        mock_control_plane, arrives_on, action="degrade", payload={"degrade_to": model}
    )
    if directive is not None:
        session._apply_directive(directive)
    assert _events(session) == []
    assert _models_called(session) == [OPENAI_MODEL]
    (warning,) = _warnings(caplog)
    assert without_place(warning) == (
        "Failed to read a degrade directive; it is refused, and what was in force stays "
        "(ValidationError)"
    )


@arrivals
def test_a_degrade_that_names_its_policy_badly_still_degrades(
    mock_control_plane: Any, arrives_on: str
) -> None:
    """Those fields only say, on the events, where the degrade comes from."""
    session = _with_policy()
    named = {"policy_id": "p", "policy_scope": 7, "token_limit": "100", "threshold_pct": True}
    directive = _arriving(
        mock_control_plane, arrives_on, action="degrade", degrade_to="small", payload=named
    )
    assert directive is not None
    session._apply_directive(directive)
    assert _models_called(session) == ["small"]
    (event,) = [e for e in _events(session) if e["event_type"] == "policy_degrade"]
    assert event["to_model"] == "small"
    assert (event["token_limit"], event["threshold_pct"]) == (None, None)
    assert event["policy_decision"]["scope"] == "server"


@arrivals
def test_the_model_a_degrade_names_beside_its_payload_counts_when_the_payload_has_none(
    mock_control_plane: Any, arrives_on: str
) -> None:
    session = _with_policy()
    directive = _arriving(
        mock_control_plane,
        arrives_on,
        action="degrade",
        degrade_to="small",
        payload={"degrade_to": None},
    )
    assert directive is not None
    session._apply_directive(directive)
    assert _models_called(session) == ["small"]
