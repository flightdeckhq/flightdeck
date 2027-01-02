"""SIGTERM / SIGINT end the session off the interrupted thread.

The handler runs on top of whatever the signal interrupted, which may hold
the session's, the policy's or the event queue's lock. It takes none of
them: the drain thread sends session_end, within one overall deadline
counted from the signal (an event's POST already under way finishes
first, unretried), while the handler polls for a bounded time; then the
signal is passed on (or, for the default action, delivered again once
session_end is out, and again until it takes effect: one that lands as
the main thread enters a blocking call is acted on only when the call
returns). The drain thread waits for a lock the interrupted
code may hold only briefly, and does without it: on Python 3.13 that code
may never release it. The one lock it cannot do without is a log
handler's: it logs nothing before session_end is out, and when it was
already waiting for that lock the directive thread ends the process. The
subprocess tests send real signals to a child; the in-process ones pin the
hand-off and the handler's decisions without a signal.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from flightdeck_sensor.core import faults
from flightdeck_sensor.core import session as session_module
from flightdeck_sensor.core.session import Session
from flightdeck_sensor.core.types import Directive, DirectiveAction, SensorConfig
from flightdeck_sensor.interceptor import base as interceptor_base
from flightdeck_sensor.transport import client as client_module
from flightdeck_sensor.transport.client import (
    SHUTDOWN_LIMIT_SECS,
    SHUTDOWN_TIMEOUT_SECS,
    SIGNAL_EXIT_LIMIT_SECS,
    ControlPlaneClient,
    DrainShutdown,
    EventQueue,
    _EventStore,
)
from tests.unit._child_process import CaptureServer, child_env, finish, read_until, start_child
from tests.unit._signal_child import (
    BOTH_BY_A_DIRECTIVE,
    BOTH_BY_A_LINE,
    BUSY,
    INFLIGHT_EVENT_TYPE,
    NO_EFFECT,
    SETTLE,
    SIGINT_DEFAULT,
    STILL_HELD,
    WAITING,
    WAITING_BRIEFLY,
)

if TYPE_CHECKING:
    from collections.abc import Callable

posix_only = pytest.mark.skipif(os.name == "nt", reason="sends POSIX signals to a child")

# A child that handles its signal correctly exits within a few seconds:
# the handler waits at most _SIGNAL_SHUTDOWN_WAIT_SECS (2 s) and the child
# holds a lock for at most a second. Before the fix it never exited
# (SIGTERM was swallowed, or the handler deadlocked), so the bound only
# has to separate seconds from forever, with room for a slow CI runner.
# It measures the sensor alone: no child is in a long call as its signal is
# sent, which could hold the signal back for as long (see the ``gap`` test).
EXIT_BOUND_SECS = 15.0

# Room on top of SHUTDOWN_TIMEOUT_SECS for a child's exit to be noticed
# once its shutdown is over, on a slow CI runner.
SHUTDOWN_SLACK_SECS = 4.0

# Gap between a first and a second signal. Standard signals do not queue:
# a second one sent before the first handler has started would be merged
# into it. The child's handler starts within milliseconds; half a second
# is far inside the handler's 2 s wait.
SECOND_SIGNAL_GAP_SECS = 0.5

# How long the test watches a child after a first SIGTERM that must not
# end it on its own (its session_end is held by a hanging control plane):
# past the handler's 2 s wait, well inside the shutdown's deadline.
FIRST_SIGNAL_WATCH_SECS = 3.0

# A forced exit ends the child at once; anything near the shutdown's own
# deadline would mean the second signal was not forcing anything.
FORCED_EXIT_BOUND_SECS = 2.0

# Upper bound for in-process waits on the drain thread.
DRAIN_WAIT_SECS = 5.0

# How long the end() another thread runs takes, in the test where a signal
# waits for it.
OTHER_END_SECS = 0.3

# How long an event's POST is held up in process, in the test of the
# deadline: long enough that a deadline counted from the end of it would
# differ from one counted from the request.
IN_FLIGHT_SECS = 0.5

# How long a test waits for a child's event to reach the capture server,
# and how often it looks.
EVENT_ARRIVAL_SECS = 15.0
POLL_SECS = 0.01

# The drain thread's interval between deliveries of a deferred signal,
# and the slack the time end() gives a shutdown has on top of its limit.
REDELIVER_INTERVAL_SECS = client_module._REDELIVER_INTERVAL_SECS
SHUTDOWN_FINISH_SLACK_SECS = client_module._SHUTDOWN_FINISH_SLACK_SECS

# How many deliveries an in-process test waits to see: the one made as the
# shutdown finishes and two more, so the repetition shows.
REDELIVERIES_SEEN = 3

# Readings of time.monotonic() around a time.sleep: the sleep never ends
# early on that clock, so this only absorbs the readings' own rounding.
CLOCK_TOLERANCE_SECS = 0.005

# How late the deliveries may stop past their window on a loaded machine
# (a late wake-up from the last sleep).
DELIVERY_SLACK_SECS = 0.5

# In the test of the deliveries' limit: what is left of the shutdown's
# limit when they start, how far past its limit a late shutdown finished,
# and the fewest deliveries either window (0.8 s or 0.5 s, an interval
# apart) shows even on a loaded machine.
CAP_LEFT_SECS = 0.3
LATE_FINISH_SECS = 5.0
MIN_DELIVERIES_IN_WINDOW = 2


def _start(capture: CaptureServer, mode: str, *args: str) -> tuple[subprocess.Popen[str], str]:
    proc = start_child("_signal_child.py", capture.url, mode, *args, env=child_env())
    session_id = ""
    for line in read_until(proc, "READY"):
        if line.startswith("SESSION "):
            session_id = line.split(" ", 1)[1]
    assert session_id, "the child printed no session id"
    return proc, session_id


def _poll(done: Callable[[], bool], timeout: float) -> bool:
    """Poll ``done`` until it is true or ``timeout`` seconds pass."""
    deadline = time.monotonic() + timeout
    while not done():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECS)
    return True


# ----------------------------------------------------------------------
# A real signal to a child process
# ----------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("lock", ["session", "queue", "policy"])
def test_sigterm_with_a_sensor_lock_held_exits_after_session_end(lock: str) -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "hold", lock)
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < EXIT_BOUND_SECS, elapsed
    assert events[-1] == "session_end", events
    assert "ALIVE" not in out


@posix_only
@pytest.mark.parametrize(
    ("option", "signum"),
    [("", signal.SIGTERM), (SIGINT_DEFAULT, signal.SIGINT)],
    ids=["sigterm", "sigint-default-action"],
)
def test_a_signal_delivered_again_that_misses_the_main_thread_still_ends_the_process(
    option: str, signum: int
) -> None:
    # The handler returned before session_end was out (the queue's lock
    # was held), and the drain thread's first delivery of the signal once
    # it was out landed as the main thread went into a 30 s sleep: Python
    # recorded it, but runs the handler only when the sleep returns. A
    # later delivery interrupts the sleep.
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "miss", *([option] if option else []))
        sent = time.monotonic()
        proc.send_signal(signum)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    assert code == -signum, (code, out, err)
    assert elapsed < EXIT_BOUND_SECS, elapsed
    assert events[-1] == "session_end", events
    assert "ALIVE" not in out


@posix_only
def test_a_missed_delivery_after_a_session_end_that_never_answers_still_ends_the_process() -> None:
    # session_end reached a control plane that never answers, so the
    # drain thread delivers the signal again only at the shutdown's
    # deadline, and that first delivery misses the sleeping main thread.
    with CaptureServer(hang_after_start=True) as capture:
        proc, session_id = _start(capture, "miss")
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < SHUTDOWN_TIMEOUT_SECS + SHUTDOWN_SLACK_SECS, elapsed
    assert events[-1] == "session_end", events


@posix_only
def test_an_application_handler_the_sensor_replaced_is_called_once() -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "count")
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        events = capture.event_types(session_id)
    # The queue's lock was held, so the sensor's handler stopped waiting
    # for the shutdown and called the application's handler, which
    # returned. The drain thread delivered nothing once the shutdown was
    # over: only a default action is left to it.
    lines = out.splitlines()
    assert code == 0, (code, out, err)
    assert "CALLS 1" in lines, lines
    assert "REDELIVERIES 0" in lines, lines
    assert events[-1] == "session_end", events


@posix_only
def test_sigterm_with_a_session_lock_that_is_never_released_still_sends_session_end() -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "leak")
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    # The lock stays held, as it does when Python 3.13 skips the cleanup
    # of the code a signal interrupted: session_end goes out without it.
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < EXIT_BOUND_SECS, elapsed
    assert events[-1] == "session_end", events


@posix_only
def test_sigterm_ends_the_process_after_session_end() -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "idle")
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    # The default action, as without the sensor: before the fix the
    # handler swallowed SIGTERM and the process kept running.
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < EXIT_BOUND_SECS, elapsed
    assert events == ["session_start", "session_end"], events


@posix_only
def test_sigterm_while_a_tool_runs_sends_the_call_before_session_end() -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "tool")
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        events = capture.event_types(session_id)
    assert code == -signal.SIGTERM, (code, out, err)
    assert events == ["session_start", "tool_call", "session_end"], events


@posix_only
def test_sigterm_with_a_hanging_control_plane_ends_within_the_shutdown_deadline() -> None:
    with CaptureServer(hang_after_start=True) as capture:
        proc, session_id = _start(capture, "idle")
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    # session_end reached a control plane that never answers: the signal
    # was held back until the shutdown's deadline, not the 20 s of two
    # full-timeout attempts, then the process ended by it.
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < SHUTDOWN_TIMEOUT_SECS + SHUTDOWN_SLACK_SECS, elapsed
    assert events[-1] == "session_end", events


@posix_only
def test_sigterm_with_an_event_post_under_way_ends_within_the_shutdown_limit() -> None:
    with CaptureServer(hang_after_start=True) as capture:
        proc, session_id = _start(capture, "inflight")
        # The capture server has the event and holds its response: the
        # drain thread is inside that POST, the usual state while events
        # flow.
        assert _poll(
            lambda: INFLIGHT_EVENT_TYPE in capture.event_types(session_id), EVENT_ARRIVAL_SECS
        )
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    # The POST under way ran to its request timeout and was not retried;
    # session_end then still got its one short attempt. Before, the
    # deadline started only after that POST and its retry: 27 s.
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < SHUTDOWN_LIMIT_SECS + SHUTDOWN_SLACK_SECS, elapsed
    assert events.count(INFLIGHT_EVENT_TYPE) == 1, events
    assert events[-1] == "session_end", events


@posix_only
@pytest.mark.parametrize("mode", ["idle", "hold"])
def test_sigint_raises_keyboard_interrupt_and_session_end_is_sent(mode: str) -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, mode, "session")
        proc.send_signal(signal.SIGINT)
        code, out, err = finish(proc)
        events = capture.event_types(session_id)
    # Python's own SIGINT handler raises KeyboardInterrupt; uncaught, the
    # interpreter exits through SIGINT, after session_end.
    assert code == -signal.SIGINT, (code, out, err)
    assert "KeyboardInterrupt" in err
    assert events[-1] == "session_end", events


@posix_only
def test_a_second_sigterm_forces_the_exit() -> None:
    with CaptureServer(hang_after_start=True) as capture:
        proc, _session_id = _start(capture, "idle")
        proc.send_signal(signal.SIGTERM)
        # session_end is held by the control plane, so the first signal's
        # default action waits for the shutdown's deadline.
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=FIRST_SIGNAL_WATCH_SECS)
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < FORCED_EXIT_BOUND_SECS, elapsed


@posix_only
def test_a_second_sigint_raises_at_once_and_session_end_is_still_sent() -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "hold-long", "session")
        proc.send_signal(signal.SIGINT)
        time.sleep(SECOND_SIGNAL_GAP_SECS)
        sent = time.monotonic()
        proc.send_signal(signal.SIGINT)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    # KeyboardInterrupt ends the main thread; the exit waits for the drain
    # thread's session_end, which does not need the session's lock.
    assert code == -signal.SIGINT, (code, out, err)
    assert elapsed < EXIT_BOUND_SECS, elapsed
    assert events[-1] == "session_end", events


@posix_only
@pytest.mark.parametrize("option", ["", BUSY], ids=["idle", "signal-at-a-call-return"])
def test_a_signal_shutdown_loads_no_module(option: str) -> None:
    # The control plane is down until the signal, so session_end's
    # response is the first one the session parses; and no SDK was used,
    # so no stream was ever settled before the shutdown settles them.
    # The child prints READY inside the try that catches the
    # KeyboardInterrupt: the signal is sent the moment READY is read, and
    # the interpreter can run its handler as the print call returns,
    # before the next statement; on a busy runner it did, outside the
    # try, and the child died of the KeyboardInterrupt with -SIGINT. With
    # BUSY that moment is pinned: the child is in a C call after READY,
    # and the handler runs as it returns.
    with CaptureServer(unavailable=True) as capture:
        proc, session_id = _start(capture, "imports", *([option] if option else []))
        capture.unavailable = False
        proc.send_signal(signal.SIGINT)
        code, out, err = finish(proc)
        events = capture.event_types(session_id)
    loaded = [
        json.loads(line.split(" ", 1)[1]) for line in out.splitlines() if line.startswith("LOADED ")
    ]
    # A first import there can wait for one the interrupted code is in the
    # middle of, and runs module code that may call exec(), which on
    # CPython clears the flag that gives a process ended by an unhandled
    # KeyboardInterrupt its SIGINT exit status.
    assert code == 0, (code, out, err)
    assert loaded == [[]], (loaded, err)
    assert events[-1] == "session_end", events


@posix_only
def test_a_signal_that_lands_as_the_main_thread_enters_a_call_waits_for_the_call() -> None:
    # Python's own behaviour with any handler written in Python, which the
    # sensor cannot change: nothing of it has run yet. ARCHITECTURE.md
    # (Shutdown and signals) says so; should this fail, a Python closes the
    # gap, and the text and this test can go.
    with CaptureServer() as capture:
        proc, _session_id = _start(capture, "gap")
        code, out, err = finish(proc)
        events = capture.event_types()
    assert events == ["session_start", NO_EFFECT, "session_end"], (events, err)
    # As the call returned: the session's end, and the default action.
    assert code == -signal.SIGTERM, (code, out, err)
    assert "ALIVE" not in out


@posix_only
def test_a_log_handler_that_does_not_return_holds_up_neither_session_end_nor_the_exit() -> None:
    # The signal landed inside a log handler of the application's, which
    # holds its lock for as long as it takes; and the shutdown has a line to
    # log, about a stream it could not settle. Logged at once, it waited for
    # that lock: no session_end, and nothing to deliver the signal again.
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "log", SETTLE)
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < EXIT_BOUND_SECS, elapsed
    assert events == ["session_start", "session_end"], events


@posix_only
def test_the_exit_is_bounded_when_the_drain_thread_was_already_waiting_for_a_log_handler() -> None:
    # It cannot be made to give up that wait, so there is no session_end,
    # but the process ends by the signal all the same.
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "log", WAITING)
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < SIGNAL_EXIT_LIMIT_SECS + SHUTDOWN_SLACK_SECS, elapsed
    assert events == ["session_start"], events


@posix_only
@pytest.mark.parametrize("held", [BOTH_BY_A_DIRECTIVE, BOTH_BY_A_LINE])
def test_the_exit_is_not_bounded_while_the_directive_thread_is_held_as_well(held: str) -> None:
    # The limit of the bound, which ARCHITECTURE.md states (Shutdown and
    # signals): nothing is left to deliver the signal again. The process
    # still ends by it, once that thread is free.
    with CaptureServer() as capture:
        proc, _session_id = _start(capture, "log", held)
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        events = capture.event_types()
    assert events[:2] == ["session_start", STILL_HELD], (events, err)
    assert code == -signal.SIGTERM, (code, out, err)


@posix_only
def test_session_end_is_sent_once_the_log_handler_the_drain_thread_waited_for_returns() -> None:
    # The usual log handler: held up only by the signal's own handler, which
    # stops waiting for the drain thread after a moment.
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "log", WAITING_BRIEFLY)
        sent = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        elapsed = time.monotonic() - sent
        events = capture.event_types(session_id)
    assert code == -signal.SIGTERM, (code, out, err)
    assert elapsed < SHUTDOWN_LIMIT_SECS, elapsed
    assert events == ["session_start", "session_end"], events


@posix_only
def test_sigterm_is_passed_on_to_the_application_handler_after_session_end() -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "chain")
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        with capture._lock:
            order = [
                e["event_type"]
                for e in capture.events
                if e.get("session_id") == session_id or e["event_type"] == "app_handler"
            ]
    assert code == 7, (code, out, err)
    assert order[-2:] == ["session_end", "app_handler"], order


@posix_only
def test_an_ignored_sigterm_stays_ignored() -> None:
    with CaptureServer() as capture:
        proc, session_id = _start(capture, "ignore")
        proc.send_signal(signal.SIGTERM)
        code, out, err = finish(proc)
        events = capture.event_types(session_id)
    # The application ignores SIGTERM, so the process carries on and the
    # session with it, ending normally at exit.
    assert code == 0, (code, out, err)
    assert "ALIVE" in out
    assert events == ["session_start", "session_end"], events


# ----------------------------------------------------------------------
# The drain thread's shutdown, in process
# ----------------------------------------------------------------------


def _client(post_event: Any = None) -> MagicMock:
    client = MagicMock(spec=ControlPlaneClient)
    client.post_event.side_effect = post_event or (lambda payload, **_limits: (None, False))
    return client


def test_offer_never_waits_for_the_queue_lock() -> None:
    store = _EventStore(maxsize=1)
    store.put_nowait("event")
    assert store.mutex.acquire()
    try:
        # As a signal handler would find it: this thread holds the lock.
        assert store.offer("wake") is False
    finally:
        store.mutex.release()
    # Free, it is put even past maxsize: it is a marker, not an event.
    assert store.offer("wake") is True
    assert [store.get_nowait(), store.get_nowait()] == ["event", "wake"]


def test_take_gives_up_on_a_held_queue_lock() -> None:
    store = _EventStore()
    store.put_nowait("event")
    holder = threading.Thread(target=store.mutex.acquire)
    holder.start()
    holder.join(DRAIN_WAIT_SECS)
    started = time.monotonic()
    assert store.take(0.1) is client_module._NOTHING
    assert time.monotonic() - started < DRAIN_WAIT_SECS
    store.mutex.release()
    assert store.take(0.1) == "event"
    assert store.take(0.1) is client_module._NOTHING


def test_the_drain_thread_posts_queued_events_before_the_final_step() -> None:
    order: list[Any] = []
    first_post = threading.Event()
    release = threading.Event()

    def post(payload: dict[str, Any], **_limits: Any) -> tuple[None, bool]:
        if payload["n"] == 0:
            first_post.set()
            release.wait(DRAIN_WAIT_SECS)
        order.append(payload["n"])
        return None, False

    queue = EventQueue(_client(post))
    for n in range(3):
        queue.enqueue({"n": n, "event_type": "post_call"})
    assert first_post.wait(DRAIN_WAIT_SECS)
    shutdown = queue.shutdown_on_drain_thread(lambda _deadline: order.append("final"))
    assert shutdown is not None
    release.set()
    assert shutdown.wait(DRAIN_WAIT_SECS)
    assert order == [0, 1, 2, "final"]
    queue._drain_thread.join(DRAIN_WAIT_SECS)
    assert not queue._drain_thread.is_alive()


def test_queued_events_are_posted_in_one_attempt_within_the_budget() -> None:
    limits: list[dict[str, Any]] = []
    first_post = threading.Event()
    release = threading.Event()

    def post(payload: dict[str, Any], **kwargs: Any) -> tuple[None, bool]:
        if payload["n"] == 0:
            first_post.set()
            release.wait(DRAIN_WAIT_SECS)
            return None, False
        limits.append(kwargs)
        return None, False

    queue = EventQueue(_client(post))
    queue.enqueue({"n": 0, "event_type": "post_call"})
    assert first_post.wait(DRAIN_WAIT_SECS)
    for n in (1, 2):
        queue.enqueue({"n": n, "event_type": "post_call"})
    deadlines: list[float] = []
    started = time.monotonic()
    shutdown = queue.shutdown_on_drain_thread(deadlines.append)
    assert shutdown is not None
    release.set()
    assert shutdown.wait(DRAIN_WAIT_SECS)
    assert [lim["max_attempts"] for lim in limits] == [1, 1]
    assert all(0 < lim["timeout"] <= client_module._FLUSH_TIMEOUT_SECS for lim in limits)
    # The final step got the whole shutdown's deadline.
    assert deadlines and deadlines[0] - started <= SHUTDOWN_TIMEOUT_SECS + 0.5


def test_the_hand_off_never_waits_for_a_held_queue_lock() -> None:
    queue = EventQueue(_client())
    assert queue._queue.mutex.acquire()
    try:
        # A signal that interrupted this thread inside a queue call: the
        # hand-off returns at once, and the drain thread, which needs the
        # lock, waits for this frame to let it go.
        started = time.monotonic()
        shutdown = queue.shutdown_on_drain_thread(lambda _deadline: None)
        assert time.monotonic() - started < 1.0
        assert shutdown is not None
        assert not shutdown.wait(0.2)
    finally:
        queue._queue.mutex.release()
    assert shutdown.wait(DRAIN_WAIT_SECS)


def test_queued_events_past_the_budget_are_dropped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(client_module, "_FLUSH_TIMEOUT_SECS", 0.0)
    posted: list[int] = []
    first_post = threading.Event()
    release = threading.Event()

    def post(payload: dict[str, Any], **_limits: Any) -> tuple[None, bool]:
        first_post.set()
        release.wait(DRAIN_WAIT_SECS)
        posted.append(payload["n"])
        return None, False

    queue = EventQueue(_client(post))
    queue.enqueue({"n": 0, "event_type": "post_call"})
    assert first_post.wait(DRAIN_WAIT_SECS)
    for n in range(1, 4):
        queue.enqueue({"n": n, "event_type": "post_call"})
    final = threading.Event()
    shutdown = queue.shutdown_on_drain_thread(lambda _deadline: final.set())
    assert shutdown is not None
    release.set()
    assert shutdown.wait(DRAIN_WAIT_SECS)
    # Reported once the shutdown is over, after it is marked finished.
    queue._drain_thread.join(DRAIN_WAIT_SECS)
    assert posted == [0]
    assert final.is_set()
    assert "3 queued events were not sent" in caplog.text


def test_directives_that_arrive_during_the_shutdown_are_dropped() -> None:
    handled: list[Directive] = []
    in_post = threading.Event()
    release = threading.Event()

    def post(payload: dict[str, Any], **_limits: Any) -> tuple[Directive, bool]:
        in_post.set()
        release.wait(DRAIN_WAIT_SECS)
        return Directive(action=DirectiveAction.SHUTDOWN, reason="late"), False

    queue = EventQueue(_client(post), directive_handler=handled.append)
    queue.enqueue({"event_type": "post_call"})
    assert in_post.wait(DRAIN_WAIT_SECS)
    shutdown = queue.shutdown_on_drain_thread(lambda _deadline: None)
    assert shutdown is not None
    release.set()
    assert shutdown.wait(DRAIN_WAIT_SECS)
    assert queue._directive_thread is not None
    queue._directive_thread.join(DRAIN_WAIT_SECS)
    assert handled == []


def test_a_deferred_signal_is_delivered_again_once_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivered: list[int] = []
    monkeypatch.setattr(client_module, "_redeliver", delivered.append)
    release = threading.Event()
    queue = EventQueue(_client())
    shutdown = queue.shutdown_on_drain_thread(
        lambda _deadline: release.wait(DRAIN_WAIT_SECS) and None
    )
    assert shutdown is not None
    # A handler that is not installed: the deliveries after the first,
    # which go only to the handler that asked, stop at once (they are
    # pinned below).
    not_installed = object()
    assert shutdown.redeliver_when_finished(signal.SIGTERM, not_installed) is False
    release.set()
    assert shutdown.wait(DRAIN_WAIT_SECS)
    # The drain thread marks the shutdown finished before it delivers (so
    # a caller asking in the same instant cannot be missed); it has
    # delivered once it has exited.
    queue._drain_thread.join(DRAIN_WAIT_SECS)
    assert not queue._drain_thread.is_alive()
    assert delivered == [signal.SIGTERM]
    # Asked once it has finished: the caller acts on the signal itself.
    assert shutdown.redeliver_when_finished(signal.SIGTERM, not_installed) is True
    assert delivered == [signal.SIGTERM]


def _record_deliveries(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, float]]:
    """Replace the drain thread's delivery of a signal with a record of
    each one: the signal and when (``time.monotonic()``)."""
    made: list[tuple[int, float]] = []
    monkeypatch.setattr(
        client_module, "_redeliver", lambda signum: made.append((signum, time.monotonic()))
    )
    return made


def _gaps(made: list[tuple[int, float]]) -> list[float]:
    return [later[1] - earlier[1] for earlier, later in zip(made, made[1:], strict=False)]


def test_a_deferred_signal_goes_on_being_delivered_while_the_handler_that_asked_is_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _record_deliveries(monkeypatch)
    previous = signal.getsignal(signal.SIGTERM)

    def asking(_signum: int, _frame: Any) -> None:
        pass

    queue = EventQueue(_client())
    release = threading.Event()
    signal.signal(signal.SIGTERM, asking)
    try:
        shutdown = queue.shutdown_on_drain_thread(
            lambda _deadline: release.wait(DRAIN_WAIT_SECS) and None
        )
        assert shutdown is not None
        assert shutdown.redeliver_when_finished(signal.SIGTERM, asking) is False
        release.set()
        # A delivery that lands as the main thread enters a blocking call
        # is acted on only when the call returns: the next interrupts it.
        assert _poll(lambda: len(made) >= REDELIVERIES_SEEN, DRAIN_WAIT_SECS), made
        # Another handler installed in its place (the default action the
        # handler restores, or the application's): the deliveries stop.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        queue._drain_thread.join(DRAIN_WAIT_SECS)
        assert not queue._drain_thread.is_alive()
    finally:
        release.set()
        signal.signal(signal.SIGTERM, previous)
        # Stopped before the real delivery is put back.
        queue._drain_thread.join(DRAIN_WAIT_SECS)
    assert {signum for signum, _at in made} == {signal.SIGTERM}
    assert all(gap >= REDELIVER_INTERVAL_SECS - CLOCK_TOLERANCE_SECS for gap in _gaps(made)), made


@pytest.mark.parametrize(
    ("finished_past_the_limit", "window"),
    [(False, CAP_LEFT_SECS + SHUTDOWN_FINISH_SLACK_SECS), (True, SHUTDOWN_FINISH_SLACK_SECS)],
    ids=["within-the-limit", "past-the-limit"],
)
def test_deliveries_stop_at_the_shutdowns_limit(
    monkeypatch: pytest.MonkeyPatch, finished_past_the_limit: bool, window: float
) -> None:
    # Nothing ends the process (its main thread is in a long computation
    # in native code, which no signal interrupts): the deliveries stop as
    # the time end() gives the shutdown runs out, its limit and its slack
    # from the request; for a shutdown that finished past its limit, the
    # slack from then.
    made = _record_deliveries(monkeypatch)
    previous = signal.getsignal(signal.SIGTERM)

    def asking(_signum: int, _frame: Any) -> None:
        pass

    shutdown = DrainShutdown(lambda _deadline: None, lambda: True, threading.Thread())
    if finished_past_the_limit:
        shutdown.requested_at = time.monotonic() - SHUTDOWN_LIMIT_SECS - LATE_FINISH_SECS
    else:
        shutdown.requested_at = time.monotonic() - SHUTDOWN_LIMIT_SECS + CAP_LEFT_SECS
    shutdown.redeliver_when_finished(signal.SIGTERM, asking)
    signal.signal(signal.SIGTERM, asking)
    try:
        started = time.monotonic()
        shutdown.keep_delivering()
        elapsed = time.monotonic() - started
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert window - CLOCK_TOLERANCE_SECS <= elapsed < window + DELIVERY_SLACK_SECS, elapsed
    # One delivery an interval while the window lasts.
    most = round(window / REDELIVER_INTERVAL_SECS) + 1
    assert MIN_DELIVERIES_IN_WINDOW <= len(made) <= most, made


def test_a_signal_the_handler_defers_is_delivered_until_the_session_lets_its_handler_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The handler's whole hand-off: the signal's default action is left,
    # session_end is slow, so the handler returns and asks for the signal
    # with itself as the handler installed; the drain thread delivers it
    # until the session puts the default action back (teardown()).
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", 0.1)
    made = _record_deliveries(monkeypatch)
    # Passing the signal on would raise it in this process.
    raised: list[int] = []
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    session, client = _session()
    release = threading.Event()

    def slow_post(payload: dict[str, Any], **_limits: Any) -> tuple[None, bool]:
        release.wait(DRAIN_WAIT_SECS)
        return None, False

    client.post_event.side_effect = slow_post
    try:
        session._register_signal(signal.SIGTERM)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        # Returned without passing the signal on: session_end is not out yet.
        assert raised == []
        assert made == []
        release.set()
        assert _poll(lambda: len(made) >= REDELIVERIES_SEEN, DRAIN_WAIT_SECS), made
        session.release_process_hooks()
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        session.event_queue._drain_thread.join(DRAIN_WAIT_SECS)
        assert not session.event_queue._drain_thread.is_alive()
    finally:
        release.set()
        signal.signal(signal.SIGTERM, previous)
        # Stopped before the real delivery is put back.
        session.event_queue._drain_thread.join(DRAIN_WAIT_SECS)
    assert {signum for signum, _at in made} == {signal.SIGTERM}
    assert _event_types(client) == ["session_end"]


def test_a_shutdown_logs_nothing_until_it_is_over(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="flightdeck_sensor")
    logged_meanwhile: list[list[str]] = []

    def said() -> list[str]:
        return [record.getMessage() for record in caplog.records]

    def other_thread() -> None:
        logging.getLogger("flightdeck_sensor.core.session").warning("another thread's")

    def final_step(_deadline: float) -> None:
        # Through any of the package's loggers, by the fault helper or not.
        faults.log_fault(logging.getLogger("flightdeck_sensor.interceptor.base"), "a", ValueError())
        logging.getLogger("flightdeck_sensor.transport.body_limit").debug("b %d", 1)
        logging.getLogger("flightdeck_sensor").warning("c")
        other = threading.Thread(target=other_thread)
        other.start()
        other.join(DRAIN_WAIT_SECS)
        logged_meanwhile.append(said())

    queue = EventQueue(_client())
    shutdown = queue.shutdown_on_drain_thread(final_step, lambda: logged_meanwhile.append(said()))
    assert shutdown is not None
    queue._drain_thread.join(DRAIN_WAIT_SECS)
    held = ["Failed to a (ValueError)", "b 1", "c"]
    # Only this thread's lines wait; they are written, in their order and
    # with their own level, before the caller's report.
    assert logged_meanwhile == [["another thread's"], ["another thread's", *held]]
    assert [record.levelno for record in caplog.records[1:]] == [
        logging.WARNING,
        logging.DEBUG,
        logging.WARNING,
    ]
    # Nothing is left behind on the loggers.
    logging.getLogger("flightdeck_sensor").warning("later")
    assert said()[-1] == "later"
    for name in ("flightdeck_sensor", "flightdeck_sensor.interceptor.base"):
        assert logging.getLogger(name).filters == []


def test_held_lines_are_written_when_the_shutdown_fails(caplog: pytest.LogCaptureFixture) -> None:
    def final_step(_deadline: float) -> None:
        logging.getLogger("flightdeck_sensor").warning("held")
        raise ValueError

    queue = EventQueue(_client())
    assert queue.shutdown_on_drain_thread(final_step) is not None
    queue._drain_thread.join(DRAIN_WAIT_SECS)
    said = [record.getMessage() for record in caplog.records]
    assert said[0] == "held"
    assert said[1].startswith("Failed to shut down on the drain thread (ValueError")


# How a deferred signal is with the shutdown it waits for: whether one was
# asked for, how long ago the shutdown was requested, whether it has finished
# and whether the handler that asked is still installed -> whether the
# directive thread delivers it.
_LATE = SHUTDOWN_LIMIT_SECS + SHUTDOWN_FINISH_SLACK_SECS + 1.0


@pytest.mark.parametrize(
    ("asked", "ago", "finished", "installed", "delivered"),
    [
        pytest.param(True, _LATE, False, True, True, id="the drain thread is stuck"),
        pytest.param(True, SHUTDOWN_LIMIT_SECS, False, True, False, id="it still has time"),
        pytest.param(True, _LATE, True, True, False, id="it delivers the signal itself"),
        pytest.param(True, _LATE, False, False, False, id="another handler is installed"),
        pytest.param(False, _LATE, False, True, False, id="no signal was deferred"),
    ],
)
def test_a_signal_is_delivered_for_a_drain_thread_that_is_stuck(
    asked: bool,
    ago: float,
    finished: bool,
    installed: bool,
    delivered: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _record_deliveries(monkeypatch)
    previous = signal.getsignal(signal.SIGTERM)

    def asking(_signum: int, _frame: Any) -> None:
        pass

    shutdown = DrainShutdown(lambda _deadline: None, lambda: True, threading.Thread())
    if finished:
        shutdown.finish()
    if asked:
        shutdown.redeliver_when_finished(signal.SIGTERM, asking)
    shutdown.requested_at = time.monotonic() - ago
    signal.signal(signal.SIGTERM, asking if installed else signal.SIG_DFL)
    try:
        shutdown.deliver_overdue()
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert [signum for signum, _at in made] == ([signal.SIGTERM] if delivered else [])


def test_no_drain_thread_no_hand_off() -> None:
    queue = EventQueue(_client())
    queue.close()
    assert queue.shutdown_on_drain_thread(lambda _deadline: None) is None


def test_post_queued_is_a_no_op_off_the_drain_thread() -> None:
    client = _client()
    queue = EventQueue(client)
    queue.post_queued()
    queue.close()
    client.post_event.assert_not_called()


def _silent_server() -> tuple[socket.socket, list[socket.socket], str]:
    """A control plane that accepts connections and never answers: its
    listener, the connections it has accepted, and its URL."""
    listener = socket.create_server(("127.0.0.1", 0))
    accepted: list[socket.socket] = []

    def accept_forever() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            accepted.append(conn)

    threading.Thread(target=accept_forever, daemon=True).start()
    host, port = listener.getsockname()[:2]
    return listener, accepted, f"http://{host}:{port}"


def _close(listener: socket.socket, accepted: list[socket.socket]) -> None:
    listener.close()
    for conn in accepted:
        conn.close()


def test_post_event_honours_a_timeout_and_a_single_attempt() -> None:
    listener, accepted, url = _silent_server()
    client = ControlPlaneClient(server=url, token="tok")
    try:
        started = time.monotonic()
        result = client.post_event({"event_type": "session_end"}, timeout=0.3, max_attempts=1)
        elapsed = time.monotonic() - started
    finally:
        _close(listener, accepted)
    assert result == (None, False)
    # One attempt of 0.3 s; the defaults would take two of 10 s.
    assert elapsed < 2.0, elapsed
    assert len(accepted) == 1


def test_a_post_under_way_when_a_shutdown_is_requested_is_neither_retried_nor_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="flightdeck_sensor")
    listener, accepted, url = _silent_server()
    client = ControlPlaneClient(server=url, token="tok")
    try:
        # The shutdown is requested once the first attempt is under way.
        with pytest.raises(OSError):
            client.post_event(
                {"event_type": "post_call"}, timeout=0.3, shutting_down=lambda: bool(accepted)
            )
    finally:
        _close(listener, accepted)
    assert len(accepted) == 1
    # The failure is the queue's to report, once the shutdown is over.
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_waiting_for_a_shutdown_lasts_until_its_limit_from_the_request() -> None:
    # A shutdown no drain thread finishes, requested almost
    # SHUTDOWN_LIMIT_SECS ago: what end() waits is the rest of the limit
    # (and the slack), not a fresh SHUTDOWN_TIMEOUT_SECS from its call.
    shutdown = DrainShutdown(lambda _deadline: None, lambda: True, threading.Thread())
    shutdown.requested_at = time.monotonic() - SHUTDOWN_LIMIT_SECS + IN_FLIGHT_SECS
    started = time.monotonic()
    assert shutdown.wait() is False
    elapsed = time.monotonic() - started
    assert IN_FLIGHT_SECS <= elapsed < DRAIN_WAIT_SECS, elapsed


def test_the_deadline_counts_from_the_request_not_from_a_post_under_way() -> None:
    in_post = threading.Event()
    release = threading.Event()

    def post(payload: dict[str, Any], **_kwargs: Any) -> tuple[None, bool]:
        in_post.set()
        release.wait(DRAIN_WAIT_SECS)
        return None, False

    queue = EventQueue(_client(post))
    queue.enqueue({"event_type": "post_call"})
    assert in_post.wait(DRAIN_WAIT_SECS)
    deadlines: list[float] = []
    shutdown = queue.shutdown_on_drain_thread(deadlines.append)
    assert shutdown is not None
    # The post under way holds the drain thread past the request.
    threading.Timer(IN_FLIGHT_SECS, release.set).start()
    assert shutdown.wait(DRAIN_WAIT_SECS)
    assert deadlines == [shutdown.requested_at + SHUTDOWN_TIMEOUT_SECS]


def test_a_failed_session_end_is_counted_and_reported_once_the_shutdown_is_over(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", DRAIN_WAIT_SECS)
    caplog.set_level(logging.DEBUG, logger="flightdeck_sensor")
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    # Nothing listens there any more: every POST is refused.
    config = SensorConfig(
        server=f"http://127.0.0.1:{port}",
        token="tok",
        agent_flavor="test",
        agent_type="production",
        quiet=True,
    )
    session = Session(config=config, client=ControlPlaneClient(server=config.server, token="tok"))
    passed_on: list[int] = []
    session._on_signal(signal.SIGTERM, None, lambda s, _f: passed_on.append(s))
    session.event_queue._drain_thread.join(DRAIN_WAIT_SECS)
    messages = [r.getMessage() for r in caplog.records]
    assert passed_on == [signal.SIGTERM]
    assert session._ended.is_set()
    # Not logged while the shutdown ran (logging takes locks the code the
    # signal interrupted may hold), and counted for the report after it.
    assert not [m for m in messages if "unreachable" in m or "Transient failure" in m], messages
    assert [m for m in messages if "1 posts failed" in m], messages


# ----------------------------------------------------------------------
# The handler's decisions, in process (no signal is sent)
# ----------------------------------------------------------------------


def _session() -> tuple[Session, MagicMock]:
    config = SensorConfig(
        server="http://localhost:9999",
        token="tok",
        agent_flavor="test",
        agent_type="production",
        quiet=True,
    )
    client = _client()
    return Session(config=config, client=client), client


def _event_types(client: MagicMock) -> list[str]:
    return [c.args[0]["event_type"] for c in client.post_event.call_args_list]


def test_session_end_goes_out_while_the_interrupted_code_holds_the_session_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", DRAIN_WAIT_SECS)
    session, client = _session()
    lock_waits: list[float | None] = []
    real_counters = session._counters
    real_close_reason = session._sensor_close_reason

    def counters(lock_wait: float | None = None) -> tuple[int, str | None, str | None]:
        lock_waits.append(lock_wait)
        return real_counters(lock_wait)

    def close_reason(lock_wait: float | None = None) -> str | None:
        lock_waits.append(lock_wait)
        return real_close_reason(lock_wait)

    monkeypatch.setattr(session, "_counters", counters)
    monkeypatch.setattr(session, "_sensor_close_reason", close_reason)
    passed_on: list[int] = []
    with session._lock:
        started = time.monotonic()
        session._on_signal(signal.SIGTERM, None, lambda s, _f: passed_on.append(s))
        # Before the fix this call never returned: end() ran here and
        # waited for the lock this frame holds. Now session_end goes out
        # without it, while this frame still holds it.
        assert time.monotonic() - started < DRAIN_WAIT_SECS
        assert passed_on == [signal.SIGTERM]
        assert session._ended.is_set()
    assert _event_types(client) == ["session_end"]
    (call,) = client.post_event.call_args_list
    assert call.kwargs["max_attempts"] == 1
    assert 0 < call.kwargs["timeout"] <= SHUTDOWN_TIMEOUT_SECS
    # Found held before the settle, the lock was not waited for again.
    assert lock_waits == [0.0, 0.0]


def test_session_end_goes_out_when_a_thread_never_releases_the_session_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", DRAIN_WAIT_SECS)
    session, client = _session()
    session._own_tokens = 42
    held = threading.Event()
    done = threading.Event()

    def hold_for_good() -> None:
        with session._lock:
            held.set()
            done.wait(DRAIN_WAIT_SECS * 4)

    holder = threading.Thread(target=hold_for_good, daemon=True)
    holder.start()
    try:
        assert held.wait(DRAIN_WAIT_SECS)
        passed_on: list[int] = []
        started = time.monotonic()
        session._on_signal(signal.SIGTERM, None, lambda s, _f: passed_on.append(s))
        elapsed = time.monotonic() - started
        # Ended while the lock is still held, not once the holder lets go.
        ended_while_held = session._ended.is_set()
    finally:
        done.set()
        holder.join(DRAIN_WAIT_SECS)
    assert ended_while_held
    assert passed_on == [signal.SIGTERM]
    assert elapsed < SHUTDOWN_TIMEOUT_SECS, elapsed
    assert _event_types(client) == ["session_end"]
    (call,) = client.post_event.call_args_list
    assert call.args[0]["tokens_used_session"] == 42
    assert call.args[0]["close_reason"] == "normal_exit"


def test_open_streams_are_not_settled_while_a_lock_they_need_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", DRAIN_WAIT_SECS)
    session, client = _session()
    settled: list[str] = []
    monkeypatch.setattr(session, "_settle_open_streams", lambda **_kw: settled.append("settled"))
    with session.policy._lock:
        session._on_signal(signal.SIGTERM, None, lambda _s, _f: None)
    assert settled == []
    assert _event_types(client) == ["session_end"]


class _OpenStream:
    """Stands in for an open stream guard: what settle_open_guards reads."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._entered = True
        self._finalized = False
        self.settled = False

    def _settle_now(self) -> None:
        self.settled = True


def test_settling_open_streams_gives_up_on_a_held_guard_lock() -> None:
    session, _client = _session()
    stream = _OpenStream(session)
    session.open_stream_guards.add(stream)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with session.open_stream_guards_lock:
            held.set()
            release.wait(DRAIN_WAIT_SECS)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(DRAIN_WAIT_SECS)
        # Taken after the shutdown found it free: the settle still waits
        # for it only briefly, and leaves the stream as it is.
        interceptor_base.settle_open_guards(session, lock_wait=0.05)
        settled_while_held = stream.settled
    finally:
        release.set()
        holder.join(DRAIN_WAIT_SECS)
    assert not settled_while_held
    interceptor_base.settle_open_guards(session, lock_wait=0.05)
    assert stream.settled


def test_end_waits_for_the_shutdown_a_signal_started(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", 0.1)
    session, client = _session()
    release = threading.Event()
    real_post = client.post_event.side_effect

    def slow_post(payload: dict[str, Any], **limits: Any) -> tuple[None, bool]:
        release.wait(DRAIN_WAIT_SECS)
        result: tuple[None, bool] = real_post(payload, **limits)
        return result

    client.post_event.side_effect = slow_post
    session._on_signal(signal.SIGTERM, None, lambda _s, _f: None)
    assert not session._ended.is_set()
    threading.Timer(OTHER_END_SECS, release.set).start()
    # As at exit right after the signal: end() returns once session_end
    # is out, and sends no second one.
    session.end()
    assert session._ended.is_set()
    assert _event_types(client) == ["session_end"]


def test_a_second_signal_is_passed_on_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", 0.1)
    waits: list[float | None] = []
    original_wait = DrainShutdown.wait

    def recording_wait(self: DrainShutdown, timeout: float | None = None) -> bool:
        waits.append(timeout)
        return original_wait(self, timeout)

    monkeypatch.setattr(DrainShutdown, "wait", recording_wait)
    session, _client_mock = _session()
    passed_on: list[int] = []
    with session._lock:
        session._on_signal(signal.SIGTERM, None, lambda s, _f: passed_on.append(s))
        session._on_signal(signal.SIGTERM, None, lambda s, _f: passed_on.append(s))
    # Only the first signal waited for the drain thread; the second was
    # passed on at once.
    assert waits == [0.1]
    assert passed_on == [signal.SIGTERM, signal.SIGTERM]
    session.end()


def test_a_signal_that_interrupts_end_is_passed_on_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[float] = []

    def recording_wait_until(done: Any, timeout: float) -> bool:
        waited.append(timeout)
        return bool(done())

    monkeypatch.setattr(session_module, "_wait_until", recording_wait_until)
    session, _client_mock = _session()
    # end() claimed the session on this thread and has not finished: the
    # signal interrupted it, so waiting for it would wait for itself.
    assert session._end_claim.acquire(blocking=False)
    session._ending_thread = threading.get_ident()
    passed_on: list[int] = []
    session._on_signal(signal.SIGINT, None, lambda s, _f: passed_on.append(s))
    assert waited == []
    assert passed_on == [signal.SIGINT]
    session.event_queue.close()


def test_a_signal_waits_for_end_running_on_another_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A bound far above the end's own duration, so returning well before
    # it means the handler stopped waiting because end() finished.
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", DRAIN_WAIT_SECS * 6)
    session, _client_mock = _session()
    assert session._end_claim.acquire(blocking=False)
    session._ending_thread = threading.get_ident() + 1
    passed_on: list[int] = []

    # end() on the other thread, finishing after OTHER_END_SECS. Timed with
    # time.sleep, which follows the monotonic clock this test measures
    # with: a threading.Timer waits through Event.wait, which on an
    # interpreter without sem_clockwait follows the wall clock, and a step
    # of that clock (WSL2 syncs it to the host) can fire it early.
    def _end_finishes() -> None:
        time.sleep(OTHER_END_SECS)
        session._ended.set()

    end_finishes = threading.Thread(target=_end_finishes)
    started = time.monotonic()
    end_finishes.start()
    try:
        session._on_signal(signal.SIGTERM, None, lambda s, _f: passed_on.append(s))
        elapsed = time.monotonic() - started
        # The handler returned because end() had finished, not before.
        ended_on_return = session._ended.is_set()
    finally:
        end_finishes.join(DRAIN_WAIT_SECS)
    assert OTHER_END_SECS <= elapsed < DRAIN_WAIT_SECS
    assert ended_on_return
    assert passed_on == [signal.SIGTERM]
    session.event_queue.close()


def test_a_signal_stops_waiting_for_an_end_that_never_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "_SIGNAL_SHUTDOWN_WAIT_SECS", 0.2)
    session, _client_mock = _session()
    assert session._end_claim.acquire(blocking=False)
    session._ending_thread = threading.get_ident() + 1
    passed_on: list[int] = []
    started = time.monotonic()
    session._on_signal(signal.SIGTERM, None, lambda s, _f: passed_on.append(s))
    # end() on the other thread never finished, so the handler waited its
    # full bound, then passed the signal on.
    assert time.monotonic() - started >= 0.2
    assert passed_on == [signal.SIGTERM]
    session.event_queue.close()


def test_an_ignored_signal_is_left_alone() -> None:
    session, _client_mock = _session()
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        session._register_signal(signal.SIGTERM)
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, previous)
        session.end()


def test_the_handler_replaces_and_chains_a_python_handler() -> None:
    session, _client_mock = _session()
    previous = signal.getsignal(signal.SIGTERM)
    seen: list[int] = []
    signal.signal(signal.SIGTERM, lambda s, _f: seen.append(s))
    try:
        session._register_signal(signal.SIGTERM)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        assert seen == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, previous)
        session.end()
