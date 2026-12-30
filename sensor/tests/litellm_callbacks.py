"""The callbacks registered with litellm, put back after a test that adds some.

litellm keeps them in lists of its module, for the life of the process, and
refuses to add one to a list that holds 100 (``MAX_CALLBACKS``), with a
warning and nothing else. So what a test leaves there runs in the tests
after it, and enough of it costs a later one the callback it waits for,
depending on which tests share a process.

A ``litellm.Router`` is what fills them. On litellm 1.83 each one registers
four methods of its own, which stay until its ``discard()`` is called; on
1.113 it registers none.
"""

from __future__ import annotations

import collections
import contextlib
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

Lists = dict[str, list[Any]]

# The names of the integrations litellm has, which is no list of callbacks.
_NO_CALLBACKS_PREFIX = "_known"
# litellm registers its own cache by this name, once in a process, at the
# first call that needs it: a Gemini call, whichever test makes it.
_LITELLMS_OWN = "cache"


def _lists() -> Lists:
    """litellm's lists of callbacks, the lists themselves; none before
    litellm is imported."""
    module = sys.modules.get("litellm")
    if module is None:
        return {}
    return {
        name: value
        for name, value in vars(module).items()
        if name.endswith(("callback", "callbacks"))
        and not name.startswith(_NO_CALLBACKS_PREFIX)
        and isinstance(value, list)
    }


def registered() -> Lists:
    """What is registered now, by list."""
    return {name: list(value) for name, value in _lists().items()}


def restore(before: Lists) -> None:
    """Put every list back as it was in ``before``; empty for litellm
    imported since."""
    for name, value in _lists().items():
        value[:] = before.get(name, [])


@contextlib.contextmanager
def restored() -> Iterator[None]:
    """The lists after the block are what they were before it."""
    before = registered()
    try:
        yield
    finally:
        restore(before)


def left_since(before: Lists) -> list[str]:
    """What the lists hold more of than in ``before``, for a message: each
    longer list with the callbacks new in it."""
    left = []
    for name, now in registered().items():
        now = [callback for callback in now if callback != _LITELLMS_OWN]
        then = [callback for callback in before.get(name, []) if callback != _LITELLMS_OWN]
        if len(now) > len(then):
            known = {id(callback) for callback in then}
            new = collections.Counter(_name_of(c) for c in now if id(c) not in known)
            names = (f"{count} x {each}" if count > 1 else each for each, count in new.items())
            left.append(f"litellm.{name}: {', '.join(names)}")
    return left


def _name_of(callback: Any) -> str:
    if isinstance(callback, str):
        return callback
    return getattr(callback, "__qualname__", None) or type(callback).__qualname__
