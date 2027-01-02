"""Child process for test_signal_shutdown.py.

Usage: ``_signal_child.py <capture server url> <mode> [<lock> | <option>]``

Starts a sensor session that reports to the capture server, prints
``SESSION <id>`` and ``READY``, then waits for the signal the test sends;
if none ends it, it prints ``ALIVE`` and exits normally. It waits in short
sleeps (:func:`_wait`): a signal that lands as the main thread enters a call
is acted on when the call returns, and the test sends its signal right as the
child begins to wait. The ``gap`` mode shows that case on purpose. Modes:

- ``idle``: waits holding no sensor lock.
- ``hold``: prints READY while holding the sensor lock named by <lock>
  (``session``, ``queue`` or ``policy``) on the main thread, and keeps
  holding it for ``HOLD_SECS``, so the signal lands inside the critical
  section.
- ``hold-long``: as ``hold`` for ``LONG_HOLD_SECS``, longer than any wait
  of the sensor's, so only a forced exit ends the process early.
- ``leak``: another thread takes the session's lock and never releases
  it, as when code a signal interrupted leaves it held (see
  SHUTDOWN_LOCK_WAIT_SECS in the sensor).
- ``imports``: from READY on, records every module loaded and every
  ``exec`` run, on any thread, through an audit hook; when the SIGINT
  reaches it as KeyboardInterrupt it prints them as ``LOADED <json>`` and
  exits normally. READY is printed inside the ``try`` that catches the
  KeyboardInterrupt: the test signals as soon as it reads READY, and the
  interpreter can run the handler as the print call returns, before any
  later statement starts. With ``busy`` it computes in C for a moment
  after READY (no signal handler runs inside that call), so the handler
  runs right as that call returns, as it can on a loaded machine as the
  print returns.
- ``inflight``: queues one ``INFLIGHT_EVENT_TYPE`` event before READY, so
  that against a capture server that holds its responses the drain
  thread's POST of it is under way when the signal lands.
- ``tool``: has the model's call of a tool the framework runs, which has
  not ended, when READY is printed (``core/tool_runs.py``).
- ``chain``: installs an application SIGTERM handler before ``init()``;
  it posts a marker to the capture server and exits with
  ``APP_EXIT_CODE``.
- ``ignore``: ignores SIGTERM before ``init()`` and exits normally after
  ``SHORT_WAIT_SECS``.
- ``miss``: as ``hold`` with the event queue's lock, so the handler
  returns before session_end is out and the drain thread delivers the
  signal again; then it blocks in ``time.sleep`` (inside
  :func:`_blocked`). The first of those deliveries misses: once the main
  thread is inside :func:`_blocked`, past its last check for a signal
  before the sleep, it goes to the drain thread itself, which sets
  Python's flag for the signal without interrupting the sleep -- what a
  delivery that lands just as the main thread enters a blocking call
  does. Later deliveries go to the main thread. With ``sigint`` it sets
  SIGINT to the default action before ``init()``, and the test sends
  SIGINT.
- ``count``: installs an application SIGTERM handler before ``init()``
  that counts its calls and returns, then holds the event queue's lock
  as ``hold`` does, so the sensor's handler stops waiting for the
  shutdown and calls it anyway. Once the shutdown has finished and
  ``SHORT_WAIT_SECS`` more have passed, it prints ``CALLS <n>`` and
  ``REDELIVERIES <n>`` (the drain thread's deliveries of the signal) and
  exits normally.
- ``gap``: blocks in one read, in :func:`_blocked_in_a_read`. Once the main
  thread is inside it, past its last check for a signal, another thread
  sends the signal to itself: as in ``miss``, Python has it and the read is
  not interrupted. It posts ``NO_EFFECT`` to the capture server when the
  sensor's handler has not run ``NO_EFFECT_SECS`` later, else ``EFFECT``, and
  only then lets the read return.
- ``log``: holds a log handler's lock on the main thread, inside the
  handler, and prints READY there, so the signal lands in it. By <option>:
  ``settle`` leaves a stream to settle whose settle fails, so the shutdown
  has a line to log; with ``waiting`` the drain thread is waiting for that
  lock before READY, to log an event it could not post. The handler does not
  return until ``WAIT_SECS`` have passed, except with ``waiting-briefly``:
  then it returns as soon as the sensor's signal handler has. With
  ``both-by-a-directive`` and ``both-by-a-line`` the directive thread is held
  before READY as well as the drain thread: by the handler of a custom
  directive, or by a line of its own for the same log handler. Still in the
  log handler, the main thread posts ``STILL_HELD`` once the time in which the
  process should have ended is over (cut to ``SHORT_EXIT_LIMIT_SECS`` here),
  and then lets the directive thread go: the directive's handler returns, or
  the log handler does.

A lock is held in a ``time.sleep`` loop, not a busy loop: on Python 3.13
an exception a signal handler raises while the interrupted code is at a
loop's back-edge can skip that code's ``with`` exit, which would leave the
lock held for good. The ``leak`` mode covers that case on purpose.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.request
from typing import TYPE_CHECKING, Any

from tests.network_guard import install_in_child

if TYPE_CHECKING:
    from collections.abc import Callable

# How long ``hold`` keeps the lock: the test sends its signal as soon as it
# reads READY, so a second is ample for the signal to land while it is held.
HOLD_SECS = 1.0
# Longer than every sensor wait put together, so a child in ``hold-long``
# exits within it only when a signal forces the exit.
LONG_HOLD_SECS = 30.0
# Sleep between checks of the hold's deadline.
HOLD_POLL_SECS = 0.01
# How long the child waits for a signal that should end it.
WAIT_SECS = 30.0
# How long ``ignore`` waits before exiting on its own.
SHORT_WAIT_SECS = 1.0
APP_EXIT_CODE = 7
# The event ``inflight`` queues (test_signal_shutdown.py looks for it).
INFLIGHT_EVENT_TYPE = "tool_call"
# The tool ``tool`` leaves running.
RUNNING_TOOL = "slow_tool"
# The ``imports`` option that computes in C after READY (see the module
# docstring), and how much: tens of milliseconds and more, far longer
# than the test takes to send its signal once it reads READY.
BUSY = "busy"
BUSY_RANGE = 20_000_000
# The ``miss`` option that sends SIGINT, with SIGINT set to the default
# action, instead of SIGTERM.
SIGINT_DEFAULT = "sigint"
# What ``gap`` posts, and how long it gives the signal to take effect: the
# handler starts within a millisecond of a signal that interrupts a call.
NO_EFFECT = "signal_had_no_effect"
EFFECT = "signal_took_effect"
NO_EFFECT_SECS = 0.5
# The options of ``log``.
SETTLE = "settle"
WAITING = "waiting"
WAITING_BRIEFLY = "waiting-briefly"
BOTH_BY_A_DIRECTIVE = "both-by-a-directive"
BOTH_BY_A_LINE = "both-by-a-line"
# The bound on the exit in those two (SIGNAL_EXIT_LIMIT_SECS is 12 s), what
# they post when it has passed, and how long after it: three looks of the
# directive thread's, had it not been held.
SHORT_EXIT_LIMIT_SECS = 2.0
STILL_HELD = "still_held"
STILL_HELD_AFTER_SECS = 3.0
# The two threads of the sensor's.
DRAIN_THREAD = "flightdeck-event-queue"
DIRECTIVE_THREAD = "flightdeck-directive-queue"


def _wait(seconds: float) -> None:
    """Wait for the test's signal in short sleeps (see the module docstring).
    A function of its own: on Python 3.13 an exception raised at a loop's
    back-edge can miss the ``except`` around the loop."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(HOLD_POLL_SECS)


def _blocked() -> None:
    """Where ``miss`` waits for a signal: a sleep with no check for a
    signal between this function's start and the sleep's system call."""
    time.sleep(WAIT_SECS)


def _blocked_in_a_read(fd: int) -> None:
    """Where ``gap`` waits: as :func:`_blocked`, until a byte can be read."""
    os.read(fd, 1)


def _main_thread_is_in(function: Callable[..., None]) -> bool:
    """Whether the main thread is inside ``function``, :func:`_blocked` or
    :func:`_blocked_in_a_read`. Asked by a thread that holds the GIL, so the
    main thread is not running Python: it is in the call, or about to enter
    it, past its last check for a signal (a frame's first check runs before
    it can let the GIL go)."""
    frame = sys._current_frames().get(threading.main_thread().ident or 0)
    return frame is not None and frame.f_code is function.__code__


def _miss_first_redelivery() -> None:
    """Make the drain thread's first delivery of a signal miss the main
    thread (see the ``miss`` mode); later ones go through."""
    from flightdeck_sensor.transport import client as transport

    deliver = transport._redeliver
    made: list[int] = []

    def first_one_misses(signum: int) -> None:
        made.append(signum)
        if len(made) > 1:
            deliver(signum)
            return
        deadline = time.monotonic() + WAIT_SECS
        while not _main_thread_is_in(_blocked) and time.monotonic() < deadline:
            time.sleep(HOLD_POLL_SECS)
        signal.pthread_kill(threading.get_ident(), signum)

    transport._redeliver = first_one_misses


def _count_redeliveries() -> list[int]:
    """Record the drain thread's deliveries of a signal (passed through);
    returns the list they are recorded in."""
    from flightdeck_sensor.transport import client as transport

    deliver = transport._redeliver
    made: list[int] = []

    def counted(signum: int) -> None:
        made.append(signum)
        deliver(signum)

    transport._redeliver = counted
    return made


def _post_marker(server: str, name: str) -> None:
    request = urllib.request.Request(
        f"{server}/marker",
        data=json.dumps({"event_type": name}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        response.read()


def _signal_in_the_gap(server: str, session: Any, let_go: int) -> None:
    """The other thread of the ``gap`` mode; ``let_go`` ends the read."""
    while not _main_thread_is_in(_blocked_in_a_read):
        time.sleep(HOLD_POLL_SECS)
    signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
    deadline = time.monotonic() + NO_EFFECT_SECS
    while session._signal_shutdown is None and time.monotonic() < deadline:
        time.sleep(HOLD_POLL_SECS)
    _post_marker(server, NO_EFFECT if session._signal_shutdown is None else EFFECT)
    os.write(let_go, b".")


class _WatchedLock:
    """A log handler's lock that notes which threads have come for it."""

    def __init__(self, lock: Any) -> None:
        self._lock = lock
        self._came: set[str] = set()

    def wait_until_wanted_by(self, thread: str) -> None:
        while thread not in self._came:
            time.sleep(HOLD_POLL_SECS)

    def acquire(self, *args: Any, **kwargs: Any) -> Any:
        self._came.add(threading.current_thread().name)
        return self._lock.acquire(*args, **kwargs)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


class _BlockedHandler(logging.Handler):
    """A log handler that does not return for the main thread's line, with
    its lock held: one that writes to a full pipe, or to a slow network."""

    def __init__(self, server: str, session: Any, option: str) -> None:
        super().__init__()
        self.lock: Any = _WatchedLock(self.lock)
        self._server = server
        self._session = session
        self._option = option
        # The handler of the custom directive: that it runs, and may return.
        self._running = threading.Event()
        self._let_go = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        if self._option != SETTLE:
            self._session.event_queue.enqueue(
                {
                    "event_type": INFLIGHT_EVENT_TYPE,
                    "session_id": self._session.config.session_id,
                }
            )
            self.lock.wait_until_wanted_by(DRAIN_THREAD)
        if self._option in (BOTH_BY_A_DIRECTIVE, BOTH_BY_A_LINE):
            self._hold_the_directive_thread()
        print("READY", flush=True)
        deadline = time.monotonic() + WAIT_SECS
        while time.monotonic() < deadline:
            time.sleep(HOLD_POLL_SECS)
            shutdown = self._session._signal_shutdown
            if shutdown is None:
                continue
            # Python is back here: the sensor's handler has returned.
            if self._option == WAITING_BRIEFLY:
                return
            if self._option in (BOTH_BY_A_DIRECTIVE, BOTH_BY_A_LINE):
                _wait(STILL_HELD_AFTER_SECS)
                _post_marker(self._server, STILL_HELD)
                if self._option == BOTH_BY_A_LINE:
                    return
                self._let_go.set()
                _wait(WAIT_SECS)

    def _hold_the_directive_thread(self) -> None:
        import flightdeck_sensor
        from flightdeck_sensor.core.types import Directive, DirectiveAction
        from flightdeck_sensor.transport import client as transport

        transport.SIGNAL_EXIT_LIMIT_SECS = SHORT_EXIT_LIMIT_SECS
        fingerprint = ""
        if self._option == BOTH_BY_A_DIRECTIVE:

            @flightdeck_sensor.directive("hold")
            def hold(_context: Any) -> None:
                self._running.set()
                self._let_go.wait()

            fingerprint = flightdeck_sensor._directive_registry["hold"].fingerprint
        # Of a directive nobody registered the sensor logs that it knows none.
        payload = {"directive_name": "hold", "fingerprint": fingerprint, "parameters": {}}
        directive = Directive(action=DirectiveAction.CUSTOM, reason="", payload=payload)
        self._session.event_queue._directive_queue.put((directive,))
        if self._option == BOTH_BY_A_DIRECTIVE:
            self._running.wait()
        else:
            self.lock.wait_until_wanted_by(DIRECTIVE_THREAD)


def _log_from_a_blocked_handler(server: str, session: Any, option: str) -> None:
    """The ``log`` mode, up to the return of the handler."""
    post = session.client.post_event

    def refuses_the_event(payload: dict[str, Any], **limits: Any) -> Any:
        if payload["event_type"] == INFLIGHT_EVENT_TYPE:
            raise ValueError("this event cannot be posted")
        return post(payload, **limits)

    def broken() -> None:
        raise ValueError("this stream cannot be settled")

    session.client.post_event = refuses_the_event
    if option == SETTLE:
        session.queued_stream_settles.append(broken)
    logging.getLogger().addHandler(_BlockedHandler(server, session, option))
    logging.getLogger("application").warning("a line of the application's")


def main() -> None:
    # Before the sensor is imported: what it refuses fails the test.
    install_in_child()
    server, mode = sys.argv[1], sys.argv[2]
    # The lock a hold mode holds, or another mode's option.
    option = sys.argv[3] if len(sys.argv) > 3 else ""

    if mode == "chain":

        def app_handler(signum: int, frame: Any) -> None:
            _post_marker(server, "app_handler")
            os._exit(APP_EXIT_CODE)

        signal.signal(signal.SIGTERM, app_handler)
    elif mode == "ignore":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    elif mode == "miss":
        if option == SIGINT_DEFAULT:
            signal.signal(signal.SIGINT, signal.SIG_DFL)
        _miss_first_redelivery()
    app_calls: list[int] = []
    redeliveries: list[int] = []
    if mode == "count":
        redeliveries = _count_redeliveries()
        signal.signal(signal.SIGTERM, lambda signum, _frame: app_calls.append(signum))

    import flightdeck_sensor

    flightdeck_sensor.init(server=server, token="tok", quiet=True, agent_type="coding")
    session = flightdeck_sensor._session
    assert session is not None
    print(f"SESSION {session.config.session_id}", flush=True)

    if mode in ("miss", "count"):
        with session.event_queue._queue.mutex:
            print("READY", flush=True)
            deadline = time.monotonic() + HOLD_SECS
            while time.monotonic() < deadline:
                time.sleep(HOLD_POLL_SECS)
        if mode == "miss":
            _blocked()
            print("ALIVE", flush=True)
            return
        # The signal normally lands during the hold; on a loaded machine it
        # can land just after it.
        deadline = time.monotonic() + WAIT_SECS
        while session._signal_shutdown is None and time.monotonic() < deadline:
            time.sleep(HOLD_POLL_SECS)
        shutdown = session._signal_shutdown
        assert shutdown is not None, "the signal started no shutdown"
        shutdown.wait()
        time.sleep(SHORT_WAIT_SECS)
        print(f"CALLS {len(app_calls)}", flush=True)
        print(f"REDELIVERIES {len(redeliveries)}", flush=True)
        return
    if mode in ("hold", "hold-long"):
        lock = {
            "session": session._lock,
            "queue": session.event_queue._queue.mutex,
            "policy": session.policy._lock,
        }[option]
        with lock:
            print("READY", flush=True)
            deadline = time.monotonic() + (HOLD_SECS if mode == "hold" else LONG_HOLD_SECS)
            while time.monotonic() < deadline:
                time.sleep(HOLD_POLL_SECS)
    elif mode == "leak":
        held = threading.Event()

        def hold_for_good() -> None:
            session._lock.acquire()
            held.set()
            threading.Event().wait()

        threading.Thread(target=hold_for_good, daemon=True).start()
        held.wait()
        print("READY", flush=True)
    elif mode == "imports":
        loaded: list[str] = []

        def record(event: str, args: tuple[Any, ...]) -> None:
            if event == "import":
                loaded.append(f"import {args[0]}")
            elif event == "exec":
                code = args[0]
                where = f"{getattr(code, 'co_filename', '?')}:{getattr(code, 'co_name', '?')}"
                loaded.append(f"exec {where}")

        sys.addaudithook(record)
        try:
            print("READY", flush=True)
            if option == BUSY:
                sum(range(BUSY_RANGE))
            _wait(WAIT_SECS)
        except KeyboardInterrupt:
            print(f"LOADED {json.dumps(loaded)}", flush=True)
            return
    elif mode == "inflight":
        session.event_queue.enqueue(
            {"event_type": INFLIGHT_EVENT_TYPE, "session_id": session.config.session_id}
        )
        print("READY", flush=True)
    elif mode == "tool":
        from flightdeck_sensor.core.tool_runs import ToolRuns
        from flightdeck_sensor.core.types import EventType

        runs = ToolRuns(session, lambda _name: True)
        payload = session._build_payload(EventType.TOOL_CALL, tool_name=RUNNING_TOOL)
        assert runs.hold("call_1", RUNNING_TOOL, payload)
        runs.started("call_1")
        print("READY", flush=True)
    elif mode == "gap":
        read_end, write_end = os.pipe()
        threading.Thread(
            target=_signal_in_the_gap, args=(server, session, write_end), daemon=True
        ).start()
        print("READY", flush=True)
        _blocked_in_a_read(read_end)
    elif mode == "log":
        _log_from_a_blocked_handler(server, session, option)
    else:
        print("READY", flush=True)
    _wait(SHORT_WAIT_SECS if mode == "ignore" else WAIT_SECS)
    print("ALIVE", flush=True)


if __name__ == "__main__":
    main()
