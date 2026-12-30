"""The log line of a fault the sensor caught.

The sensor catches its own faults and goes on, so its log is where they
show. The text of an exception, and a traceback, can quote what the
failing code was given: a prompt, a tool's input, a provider's answer. So
a line about a fault holds neither, at any level and whatever the capture
setting. It says what the sensor failed to do, the exception's class name,
and where in the sensor's own code it was raised.

Every such line is written here. ``tests/unit/test_fault_log_lines.py``
reads the package's source and fails when another logging call is given an
exception.

A fault that comes from a shape (an SDK newer than the sensor knows, an
object it cannot read) comes again on every call, so a line is a WARNING
the first time in a session and then only now and again
(:func:`_times_not_shown`).
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import threading
import time
from typing import TYPE_CHECKING
from urllib.error import HTTPError

if TYPE_CHECKING:
    from collections.abc import Iterator

# The package's name, which all its loggers' names begin with.
_PACKAGE = __name__.partition(".")[0]
# The package's own directory, as its modules' code names their files.
_PACKAGE_DIR = os.path.dirname(os.path.dirname(__file__)) + os.sep

# How long a line that was a WARNING is a DEBUG line when it comes again. A
# line can say that enforcement is off, so it must come back often enough for
# somebody who reads the last quarter of an hour of a log to meet it; ten
# minutes is at most 144 a day for each fault, however many calls are made.
_REMIND_AFTER_SECS = 600.0

# How many lines are remembered. The package has some 130 places that log a
# WARNING through here, and a process with faults meets a few of them, so this
# holds them all. A line can name a directive or a flavor, though, whose names
# are not the sensor's to bound, so the memory is: about 120 KB when full.
_MAX_REMEMBERED = 256


class _Remembered:
    """A line since its last WARNING: when that was, and a counter of the
    times it was not shown since. ``next_one`` holds the entry that takes its
    place, put there by whichever thread shows the line again."""

    __slots__ = ("at", "next_one", "not_shown")

    def __init__(self, at: float) -> None:
        self.at = at
        self.not_shown = itertools.count()
        self.next_one: dict[str, _Remembered] = {}


# (logger, line) -> since its last WARNING.
_remembered: dict[tuple[str, str], _Remembered] = {}


def _times_not_shown(line: tuple[str, str]) -> int | None:
    """Whether a line is to be a WARNING now: how often it came since it last
    was one (0 the first time), or None to log it at DEBUG level.

    It runs inside the caller's call, on any thread, and a signal can
    interrupt it at any point and run the application's code, which can call
    the sensor. So there is no lock to wait for: the one thread that shows a
    line is the one whose entry ``dict.setdefault`` keeps, which is a single
    step of the interpreter, and a thread that comes to an old entry puts its
    follower in place, so nothing is left half done. The number can miss a
    few that were logged at the very moment of a reminder."""
    now = time.monotonic()
    entry = _remembered.get(line)
    if entry is None:
        new = _Remembered(now)
        entry = _remembered.setdefault(line, new)
        if entry is new:
            _forget_the_oldest()
            return 0
    if now - entry.at >= _REMIND_AFTER_SECS:
        new = _Remembered(now)
        follower = entry.next_one.setdefault("", new)
        _remembered[line] = follower
        if follower is new:
            return next(entry.not_shown)
        entry = follower
    next(entry.not_shown)
    return None


def _forget_the_oldest() -> None:
    """Keep the memory within its bound: forget the lines whose WARNING is the
    oldest. One that comes again is then a WARNING as if it were new."""
    while len(_remembered) > _MAX_REMEMBERED:
        try:
            oldest = min(list(_remembered.items()), key=lambda item: item[1].at)[0]
        except RuntimeError:
            return  # another thread changed it meanwhile; the next new line tries again
        _remembered.pop(oldest, None)


def forget_lines() -> None:
    """A session starts: each line is a WARNING again the first time. An
    application can end a session and start one with another address or token,
    and must hear that this one does not work either."""
    _remembered.clear()


def _write(log: logging.Logger, level: int, line: str) -> None:
    """Log ``line``, a WARNING only when it is not one that was shown lately.
    The record names the line that called the caller of this."""
    if level == logging.WARNING:
        times: int | None = 0
        with contextlib.suppress(Exception):  # then the line is shown
            times = _times_not_shown((log.name, line))
        if times is None:
            level = logging.DEBUG
        elif times:
            line = f"{line} [and {times} more since the last warning, logged at debug level]"
    log.log(level, line, stacklevel=3)


def _raised_at(exc: BaseException) -> str | None:
    """The innermost frame of ``exc``'s traceback inside the package, as
    ``interceptor/base.py:1045``; ``None`` when it was raised in none. For
    an exception the caller's code or an SDK raised, that is the sensor's
    call into it. A frame holds the values of its variables, and none is
    read."""
    place = None
    at = exc.__traceback__
    while at is not None:
        file = at.tb_frame.f_code.co_filename
        if file.startswith(_PACKAGE_DIR):
            place = f"{file[len(_PACKAGE_DIR) :].replace(os.sep, '/')}:{at.tb_lineno}"
        at = at.tb_next
    return place


def log_fault(
    log: logging.Logger, what: str, exc: BaseException, *, level: int = logging.WARNING
) -> None:
    """Log that the sensor failed to ``what``, with ``exc``'s class name, the
    status of an HTTP answer that refused the sensor, and where in the sensor
    it was raised.

    A WARNING, the default, is for a fault that costs what the user would
    miss: an event, a run, a call's content, enforcement; one that comes
    again is a WARNING only now and again. ``level`` is ``logging.DEBUG``
    for one after which the sensor goes on another way. ``what`` is the
    sensor's own words; it can name an event, a tool or a module, never quote
    content. Never raises: what calls this is failing open."""
    with contextlib.suppress(Exception):
        fault = type(exc).__name__
        if isinstance(exc, HTTPError) and type(exc.code) is int:
            fault = f"{fault} {exc.code}"
        place = _raised_at(exc)
        if place is not None:
            fault = f"{fault} at {place}"
        _write(log, level, f"Failed to {what} ({fault})")


class _Held(logging.Filter):
    """Keeps the lines one thread logs from being written."""

    def __init__(self) -> None:
        super().__init__()
        self._thread = threading.get_ident()
        self.records: list[logging.LogRecord] = []

    def filter(self, record: logging.LogRecord) -> bool:
        if threading.get_ident() != self._thread:
            return True
        self.records.append(record)
        return False


@contextlib.contextmanager
def lines_held() -> Iterator[None]:
    """Hold back what this thread logs through the package's loggers, and write
    it when the block is over.

    A log handler has a lock, and holds it for as long as it takes to write a
    line: for good on a pipe nobody reads. The code a signal interrupted can be
    in there, so the thread that ends the session for that signal must not come
    to that lock before session_end is out. Nothing here takes a lock itself."""
    held = _Held()
    loggers = {
        name: logger
        for name, logger in list(logging.Logger.manager.loggerDict.items())
        if isinstance(logger, logging.Logger) and name.partition(".")[0] == _PACKAGE
    }
    for logger in loggers.values():
        logger.addFilter(held)
    try:
        yield
    finally:
        for logger in loggers.values():
            logger.removeFilter(held)
        for record in held.records:
            with contextlib.suppress(Exception):
                loggers[record.name].handle(record)


def log_warning(log: logging.Logger, line: str) -> None:
    """Log a line of the sensor's own as a WARNING, now and again when it comes
    again, as a fault's is. Never raises."""
    with contextlib.suppress(Exception):
        _write(log, logging.WARNING, line)
