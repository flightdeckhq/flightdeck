"""Tests for ControlPlaneClient, retry logic, and EventQueue."""

from __future__ import annotations

import dataclasses
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from flightdeck_sensor.core import faults
from flightdeck_sensor.core.exceptions import DirectiveError
from flightdeck_sensor.core.types import Directive, DirectiveAction, SubagentScope
from flightdeck_sensor.transport.body_limit import MAX_EVENT_BODY_BYTES
from flightdeck_sensor.transport.client import (
    _MAX_QUEUE_SIZE,
    ControlPlaneClient,
    EventQueue,
)
from flightdeck_sensor.transport.retry import with_retry


def test_post_event_returns_none_on_null_directive(mock_control_plane: Any) -> None:
    mock_control_plane["set_response"]({"status": "ok", "directive": None})
    client = ControlPlaneClient(mock_control_plane["url"], "tok")
    directive, attached = client.post_event({"session_id": "123", "event_type": "post_call"})
    assert directive is None
    assert attached is False


def test_post_event_returns_directive_when_present(mock_control_plane: Any) -> None:
    mock_control_plane["set_response"](
        {
            "status": "ok",
            "directive": {"action": "shutdown", "reason": "kill_switch", "grace_period_ms": 3000},
        }
    )
    client = ControlPlaneClient(mock_control_plane["url"], "tok")
    directive, attached = client.post_event({"session_id": "123", "event_type": "post_call"})
    assert directive is not None
    assert isinstance(directive, Directive)
    assert directive.action == DirectiveAction.SHUTDOWN
    assert directive.reason == "kill_switch"
    assert attached is False


def test_post_event_returns_attached_true_when_backend_attaches(
    mock_control_plane: Any,
) -> None:
    """Ingestion sets attached=true on session_start envelopes
    whose session_id maps to an existing sessions row. The sensor
    surfaces the flag alongside the directive so Session._post_event
    can emit the INFO log."""
    mock_control_plane["set_response"](
        {
            "status": "ok",
            "directive": None,
            "attached": True,
        }
    )
    client = ControlPlaneClient(mock_control_plane["url"], "tok")
    directive, attached = client.post_event({"session_id": "abc", "event_type": "session_start"})
    assert directive is None
    assert attached is True


def test_post_event_keeps_an_oversized_event_within_the_body_limit(
    mock_control_plane: Any,
) -> None:
    client = ControlPlaneClient(mock_control_plane["url"], "tok")
    payload = {
        "session_id": "123",
        "event_type": "post_call",
        "tokens_input": 900_000,
        "has_content": True,
        "content": {"messages": [{"role": "user", "content": "x" * (2 * 1024 * 1024)}]},
    }
    client.post_event(payload)
    [request] = mock_control_plane["requests"]
    sent = request["body"]
    assert sent["tokens_input"] == 900_000
    assert len(json.dumps(sent)) <= MAX_EVENT_BODY_BYTES
    assert sent["content"]["messages"][0]["content"].endswith("bytes to fit the event size limit]")


def test_post_heartbeat_returns_the_sessions_directive(mock_control_plane: Any) -> None:
    mock_control_plane["set_response"](
        {
            "status": "ok",
            "directive": {"action": "shutdown", "reason": "manual", "grace_period_ms": 0},
        }
    )
    client = ControlPlaneClient(mock_control_plane["url"], "tok")
    directive = client.post_heartbeat("sdk-run")
    assert directive is not None
    assert directive.action == DirectiveAction.SHUTDOWN
    [request] = mock_control_plane["requests"]
    assert request["body"] == {"session_id": "sdk-run"}


def test_post_heartbeat_fails_open_whatever_the_unavailability_policy() -> None:
    client = ControlPlaneClient("http://127.0.0.1:1", "tok", unavailable_policy="halt")
    assert client.post_heartbeat("sdk-run") is None


def test_connectivity_failure_continue_returns_none() -> None:
    client = ControlPlaneClient("http://127.0.0.1:1", "tok", unavailable_policy="continue")
    directive, attached = client.post_event({"session_id": "x", "event_type": "post_call"})
    assert directive is None
    assert attached is False


def test_connectivity_failure_halt_raises() -> None:
    client = ControlPlaneClient("http://127.0.0.1:1", "tok", unavailable_policy="halt")
    with pytest.raises(DirectiveError):
        client.post_event({"session_id": "x", "event_type": "post_call"})


def test_retry_fires_with_exponential_backoff() -> None:
    call_count = 0

    def failing_fn() -> str:
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise ConnectionError("fail")
        return "ok"

    with patch("flightdeck_sensor.transport.retry.time.sleep"):
        result = with_retry(failing_fn, max_attempts=3, backoff_base=0.1)
    assert result == "ok"
    assert call_count == 3


def test_retry_stops_once_should_retry_says_no(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[int] = []

    def failing_fn() -> str:
        calls.append(1)
        raise ConnectionError("fail")

    with (
        patch("flightdeck_sensor.transport.retry.time.sleep") as sleep,
        pytest.raises(ConnectionError),
    ):
        with_retry(failing_fn, max_attempts=3, should_retry=lambda: False)
    assert len(calls) == 1
    sleep.assert_not_called()
    assert "Transient failure" not in caplog.text


def test_retry_stops_when_should_retry_turns_no_during_the_backoff() -> None:
    calls: list[int] = []
    answers = iter([True, False])

    def failing_fn() -> str:
        calls.append(1)
        raise ConnectionError("fail")

    with (
        patch("flightdeck_sensor.transport.retry.time.sleep"),
        pytest.raises(ConnectionError),
    ):
        # Yes before the backoff, no after it.
        with_retry(failing_fn, max_attempts=3, should_retry=lambda: next(answers))
    assert len(calls) == 1


# ------------------------------------------------------------------
# EventQueue tests
# ------------------------------------------------------------------


class TestEventQueue:
    """Tests for the non-blocking EventQueue."""

    def test_enqueue_does_not_block(self) -> None:
        mock_client = MagicMock(spec=ControlPlaneClient)
        eq = EventQueue(mock_client)
        try:
            t0 = time.monotonic()
            for i in range(5):
                eq.enqueue({"i": i})
            elapsed = time.monotonic() - t0
            # enqueue should return near-instantly (well under 1 s)
            assert elapsed < 1.0
        finally:
            eq.close()

    def test_queue_full_drops_oldest(self, caplog: pytest.LogCaptureFixture) -> None:
        mock_client = MagicMock(spec=ControlPlaneClient)
        # Slow client so drain thread doesn't empty the queue
        mock_client.post_event.side_effect = lambda _payload, **_kwargs: (
            time.sleep(10),
            None,
            False,
        )[1:]
        eq = EventQueue(mock_client)
        try:
            # Fill to capacity (drain thread may consume one, so overshoot)
            for i in range(_MAX_QUEUE_SIZE + 5):
                eq.enqueue({"i": i})
            with caplog.at_level(logging.WARNING, logger="flightdeck_sensor.transport.client"):
                eq.enqueue({"overflow": True})
            # Should have logged the overflow warning at least once
            assert any("Event queue full" in r.message for r in caplog.records)
        finally:
            eq.close()

    def test_every_drop_has_a_line_and_the_next_warning_their_number(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first drop is a WARNING. A queue stays full while the control
        plane is slow or down and the agent is busy, and then every event
        drops one: each still has its own line, at DEBUG level, and the next
        WARNING says how many there were, so that how much was lost can
        always be read in the log.
        """
        # The drain thread takes one event and then blocks in post_event.
        # `draining` is set once it is blocked there, so the queue is
        # static from then on except for the test's own enqueues.
        draining = threading.Event()

        def blocking_post(_: object, **_kwargs: object) -> tuple[None, bool]:
            draining.set()
            time.sleep(10)
            return None, False

        mock_client = MagicMock(spec=ControlPlaneClient)
        mock_client.post_event.side_effect = blocking_post
        eq = EventQueue(mock_client)
        try:
            for i in range(_MAX_QUEUE_SIZE + 50):
                eq.enqueue({"i": i})
            assert draining.wait(timeout=5), "drain thread never took an event"
            # The drain thread's pop may have landed after the pre-fill;
            # top the queue back up to exactly full so every enqueue in
            # the measurement loop below has to drop one.
            while eq._queue.qsize() < _MAX_QUEUE_SIZE:
                eq.enqueue({"top_up": True})
            caplog.clear()
            faults.forget_lines()
            line = f"Event queue full ({_MAX_QUEUE_SIZE}), dropped oldest event"
            with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor.transport.client"):
                for i in range(10):
                    eq.enqueue({"overflow": i})
                assert [(r.levelname, r.message) for r in caplog.records] == [
                    ("WARNING", line),
                    *[("DEBUG", line)] * 9,
                ]
                caplog.clear()
                monkeypatch.setattr(faults, "_REMIND_AFTER_SECS", 0.0)
                eq.enqueue({"overflow": 10})
            ((level, said),) = [(r.levelname, r.message) for r in caplog.records]
            assert level == "WARNING"
            assert said == f"{line} [and 9 more since the last warning, logged at debug level]"
        finally:
            eq.close()

    def test_flush_waits_for_drain(self) -> None:
        """flush() must block until every queued item has been processed
        by the background drain thread. With the Queue.join() pattern,
        flush() relies on the drain loop calling task_done() after every
        item, so when flush() returns, mock_client.post_event must have
        been called for every enqueued item.
        """
        mock_client = MagicMock(spec=ControlPlaneClient)
        mock_client.post_event.return_value = (None, False)
        eq = EventQueue(mock_client)
        try:
            for i in range(3):
                eq.enqueue({"i": i})
            eq.flush(timeout=5.0)
            assert mock_client.post_event.call_count == 3
        finally:
            eq.close()

    @pytest.mark.parametrize(
        ("event_session", "named", "handled_for"),
        [
            # From a server that names no session: the event's own.
            ("own", None, "own"),
            ("child", None, "child"),
            ("grandchild", None, None),
            ("sdk-run", None, None),
            # The session named wins, whoever's event fetched it.
            ("child", "own", "own"),
            ("grandchild", "own", "own"),
            ("own", "child", "child"),
            ("child", "gone", None),
        ],
    )
    def test_a_directive_goes_to_the_session_it_is_addressed_to(
        self, event_session: str, named: str | None, handled_for: str | None
    ) -> None:
        """Never to the sensor's own session on the strength of the
        event's parent: a Stop for one child would stop the process."""
        directive = Directive(action=DirectiveAction.SHUTDOWN, reason="x", session_id=named)
        mock_client = MagicMock(spec=ControlPlaneClient)
        mock_client.post_event.return_value = (directive, False)
        child = SubagentScope("own", "child", "a", "n", "r")
        handled: list[str] = []
        done = threading.Event()

        def handler(received: Directive, scope: SubagentScope | None = None) -> None:
            if received.reason == "last":
                done.set()
                return
            assert received is directive
            handled.append("own" if scope is None else scope.child_session_id)

        eq = EventQueue(
            mock_client,
            directive_handler=handler,
            directive_session_id="own",
            directive_child={"child": child}.get,
        )
        try:
            eq.enqueue(
                {
                    "session_id": event_session,
                    "parent_session_id": "own",
                    "event_type": "post_call",
                }
            )
            eq.flush(timeout=5.0)
            # The directive queue is FIFO with one consumer: once this one
            # is handled, the one under test has been.
            mock_client.post_event.return_value = (
                Directive(action=DirectiveAction.SHUTDOWN, reason="last", session_id="own"),
                False,
            )
            eq.enqueue({"session_id": "own", "event_type": "post_call"})
            assert done.wait(5.0)
            assert handled == ([] if handled_for is None else [handled_for])
        finally:
            eq.close()

    def test_a_drop_is_left_to_the_caller_that_asked_for_it(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A caller that enqueues under its own lock logs the drop once it
        has released it."""
        draining = threading.Event()
        release = threading.Event()

        def blocking_post(_: object, **_kwargs: object) -> tuple[None, bool]:
            draining.set()
            release.wait(10)
            return None, False

        mock_client = MagicMock(spec=ControlPlaneClient)
        mock_client.post_event.side_effect = blocking_post
        drops: list[int] = []
        eq = EventQueue(mock_client, on_drop=lambda: drops.append(1))
        try:
            eq.enqueue({"i": -1})
            assert draining.wait(5.0)
            with caplog.at_level(logging.WARNING, logger="flightdeck_sensor.transport.client"):
                for i in range(_MAX_QUEUE_SIZE + 2):
                    eq.enqueue({"i": i})
            assert drops == [1, 1]
            assert not [r for r in caplog.records if "Event queue full" in r.message]
        finally:
            release.set()
            eq.close()

    def test_another_sessions_directive_goes_to_the_router(self) -> None:
        """A directive for an Agent SDK run's event goes to the router
        (the run's reporter), never to the sensor's own handler."""
        mock_client = MagicMock(spec=ControlPlaneClient)
        mock_client.post_event.side_effect = lambda item, **_kwargs: (
            Directive(
                action=DirectiveAction.SHUTDOWN, reason=item["session_id"], grace_period_ms=0
            ),
            False,
        )
        handled: list[str] = []
        routed: list[tuple[str, str]] = []

        def router(session_id: str, d: Directive) -> bool:
            routed.append((session_id, d.reason))
            return session_id == "sdk-run"

        eq = EventQueue(
            mock_client,
            directive_handler=lambda d: handled.append(d.reason),
            directive_session_id="own",
            directive_router=router,
        )
        try:
            eq.enqueue({"session_id": "sdk-run", "event_type": "post_call"})
            eq.enqueue({"session_id": "unknown-run", "event_type": "post_call"})
            eq.flush(timeout=5.0)
            assert routed == [("sdk-run", "sdk-run"), ("unknown-run", "unknown-run")]
            assert handled == []
        finally:
            eq.close()

    def test_a_failing_router_does_not_stop_the_drain(self) -> None:
        mock_client = MagicMock(spec=ControlPlaneClient)
        mock_client.post_event.return_value = (
            Directive(action=DirectiveAction.SHUTDOWN, reason="x", grace_period_ms=0),
            False,
        )

        def router(session_id: str, d: Directive) -> bool:
            raise RuntimeError("router broke")

        eq = EventQueue(mock_client, directive_session_id="own", directive_router=router)
        try:
            eq.enqueue({"session_id": "sdk-run", "event_type": "post_call"})
            eq.enqueue({"session_id": "sdk-run", "event_type": "post_call"})
            eq.flush(timeout=5.0)
            assert mock_client.post_event.call_count == 2
        finally:
            eq.close()

    def test_flush_completes_even_when_post_raises(self) -> None:
        """A failing POST must still call task_done() so flush() can
        return rather than blocking until the timeout. This is the
        guarantee that makes shutdown ack delivery reliable: even if
        the control plane is unreachable, flush() returns promptly so
        the agent can exit cleanly.
        """
        mock_client = MagicMock(spec=ControlPlaneClient)
        mock_client.post_event.side_effect = ConnectionError("boom")
        eq = EventQueue(mock_client)
        try:
            for i in range(3):
                eq.enqueue({"i": i})
            start = time.monotonic()
            eq.flush(timeout=5.0)
            elapsed = time.monotonic() - start
            # All three POSTs were attempted
            assert mock_client.post_event.call_count == 3
            # And flush returned long before the 5s timeout (drain
            # thread cleared the queue immediately on each failure)
            assert elapsed < 2.0
        finally:
            eq.close()


def test_parse_directive_malformed_missing_action() -> None:
    """_parse_directive returns None for a dict missing the 'action' key."""
    body = {"directive": {"id": "x", "reason": "r"}}
    result = ControlPlaneClient._parse_directive(body)
    assert result is None


def test_parse_directive_unknown_action() -> None:
    """_parse_directive returns None for an unrecognised action value."""
    body = {"directive": {"action": "unknown_future_action", "id": "x", "reason": "r"}}
    result = ControlPlaneClient._parse_directive(body)
    # DirectiveAction("unknown_future_action") raises ValueError,
    # caught internally → returns None
    assert result is None


def test_an_event_whose_content_json_cannot_write_arrives_without_it(
    mock_control_plane: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real queue and client: a post_call whose captured content
    holds the SDK's "not given" sentinel (a capture that missed it) and one
    built by the OpenAI provider from a call given that sentinel both reach
    the control plane with their tokens; the first without its content."""
    openai = pytest.importorskip("openai")
    from flightdeck_sensor.providers.openai import OpenAIProvider
    from flightdeck_sensor.transport import body_limit

    # The warning is once per kind; this test must see its own.
    monkeypatch.setattr(body_limit, "_warned_unencodable", set())

    sentinel = getattr(openai, "omit", openai.NOT_GIVEN)
    content = OpenAIProvider(capture_prompts=True).extract_content(
        {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": sentinel,
        },
        {"choices": []},
    )
    assert content is not None
    captured = {"event_type": "post_call", "session_id": "s1", "tokens_input": 7}
    queue = EventQueue(ControlPlaneClient(mock_control_plane["url"], "tok"))
    try:
        with caplog.at_level(logging.WARNING, logger="flightdeck_sensor.transport.body_limit"):
            queue.enqueue({**captured, "has_content": True, "content": {"tools": sentinel}, "n": 1})
            queue.enqueue(
                {**captured, "has_content": True, "content": dataclasses.asdict(content), "n": 2}
            )
            queue.flush()
    finally:
        queue.close()
    by_n = {r["body"]["n"]: r["body"] for r in mock_control_plane["requests"]}
    assert set(by_n) == {1, 2}
    assert by_n[1]["tokens_input"] == 7 and by_n[1]["content"] is None
    assert by_n[1]["has_content"] is False
    assert by_n[2]["has_content"] is True and by_n[2]["content"]["tools"] is None
    assert [r for r in caplog.records if "cannot be written as JSON" in r.getMessage()]


def test_parse_directive_keeps_the_session_it_is_addressed_to() -> None:
    body: dict[str, Any] = {"directive": {"action": "shutdown", "session_id": "s-1"}}
    result = ControlPlaneClient._parse_directive(body)
    assert result is not None
    assert result.session_id == "s-1"
    del body["directive"]["session_id"]
    older = ControlPlaneClient._parse_directive(body)
    assert older is not None
    assert older.session_id is None


@pytest.mark.parametrize(
    ("answer", "features"),
    [
        ({"status": "ok", "features": ["child_directives", 3]}, {"child_directives"}),
        ({"status": "ok"}, set()),
        ({"status": "ok", "features": "child_directives"}, set()),
    ],
)
def test_the_client_keeps_what_the_last_answer_listed(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], features: set[str]
) -> None:
    client = ControlPlaneClient("http://127.0.0.1:9", "tok")
    assert client.server_features == frozenset()
    client.server_features = frozenset({"before"})
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(answer).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: response)
    client.post_event({"event_type": "post_call"})
    assert client.server_features == features


def test_a_refused_event_says_nothing_about_the_features(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ControlPlaneClient("http://127.0.0.1:9", "tok")
    client.server_features = frozenset({"child_directives"})

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise urllib.error.HTTPError("u", 400, "bad", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    client.post_event({"event_type": "post_call"})
    assert client.server_features == {"child_directives"}
