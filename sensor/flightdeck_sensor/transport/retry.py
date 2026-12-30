"""Exponential backoff retry for transient HTTP failures."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, TypeVar
from urllib.error import HTTPError, URLError

from flightdeck_sensor.core.faults import log_warning

if TYPE_CHECKING:
    from collections.abc import Callable

_T = TypeVar("_T")

_log = logging.getLogger("flightdeck_sensor.transport.retry")

# Tight retry budget so the event-drain thread (the only background
# thread in the sensor, per Rule 32) is not blocked for >0.25s on
# transient failures. Worst-case blocking is one sleep of
# ``_DEFAULT_BACKOFF_BASE`` between two attempts. A looser budget
# (3 attempts with 0.5s base → up to 1.5s blocked) is long enough to
# fill the 1000-slot event queue under hot-path emission and start
# dropping events. The tighter budget fails fast and drops fewer
# events in steady-state failure conditions.
_DEFAULT_MAX_ATTEMPTS = 2
_DEFAULT_BACKOFF_BASE = 0.25


def connection_error(exc: BaseException) -> str:
    """Why the control plane cannot be reached, for a log line: the
    connection's own error (refused, timed out, a name or a certificate that
    does not hold), which is raised before any answer; of an HTTP answer its
    status alone, since the words beside it are whatever answered's."""
    return f"HTTP {exc.code}" if isinstance(exc, HTTPError) else str(exc)


def with_retry(
    fn: Callable[[], _T],
    *,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    backoff_base: float = _DEFAULT_BACKOFF_BASE,
    retryable: tuple[type[BaseException], ...] = (
        ConnectionError,
        TimeoutError,
        URLError,
        OSError,
    ),
    should_retry: Callable[[], bool] | None = None,
) -> _T:
    """Execute *fn* with exponential backoff on transient failures.

    Retries on connection errors, timeouts, and ``URLError``.
    HTTP 5xx responses must be converted to exceptions by the caller
    before reaching this function.

    *should_retry*, when given, is asked before a retry, and again after
    its backoff: once it returns False, the last failure is raised at
    once, without the retry's warning.

    Raises the final exception unchanged after *max_attempts* failures.
    """
    last_exc: BaseException | None = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except retryable as exc:
            last_exc = exc
            if attempt == max_attempts - 1 or (should_retry is not None and not should_retry()):
                break
            delay = backoff_base * (2**attempt)
            log_warning(
                _log,
                f"Transient failure (attempt {attempt + 1}/{max_attempts}), retrying in "
                f"{delay:.1f}s: {connection_error(exc)}",
            )
            time.sleep(delay)
            if should_retry is not None and not should_retry():
                break
    # Unreachable: the loop either returns or sets ``last_exc`` and
    # falls through. Explicit RuntimeError rather than
    # ``assert`` so behaviour is stable under ``python -O``.
    if last_exc is None:
        raise RuntimeError("with_retry exhausted attempts without recording an exception")
    raise last_exc
