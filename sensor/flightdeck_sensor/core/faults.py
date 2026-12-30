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
"""

from __future__ import annotations

import contextlib
import logging
import os

# The package's own directory, as its modules' code names their files.
_PACKAGE_DIR = os.path.dirname(os.path.dirname(__file__)) + os.sep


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
    """Log that the sensor failed to ``what``, with ``exc``'s class name and
    where in the sensor it was raised.

    A WARNING, the default, is for a fault that costs what the user would
    miss: an event, a run, a call's content, enforcement. ``level`` is
    ``logging.DEBUG`` for one after which the sensor goes on another way.
    ``what`` is the sensor's own words; it can name an event, a tool or a
    module, never quote content. Never raises: what calls this is failing
    open."""
    with contextlib.suppress(Exception):
        place = _raised_at(exc)
        fault = type(exc).__name__ if place is None else f"{type(exc).__name__} at {place}"
        # The record names the line that logs the fault, not this one.
        log.log(level, "Failed to %s (%s)", what, fault, stacklevel=2)
