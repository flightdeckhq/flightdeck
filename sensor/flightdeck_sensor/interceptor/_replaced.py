"""Replacing a framework's function or method, and putting it back.

The replacement carries the original, so nothing is written on the owner,
which can be a pydantic class with rules about its attributes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

_ORIGINAL_ATTR = "_flightdeck_replaced"


def is_replaced(owner: Any, name: str) -> bool:
    """Whether what ``owner`` calls ``name`` is one of :func:`replace`'s."""
    return hasattr(getattr(owner, name, None), _ORIGINAL_ATTR)


def replace(owner: Any, name: str, wrap: Callable[[Callable[..., Any]], Any]) -> None:
    """Replace the ``name`` that ``owner`` (a module or a class) defines with
    ``wrap`` of it. Nothing when it defines none, or it is replaced already."""
    original = owner.__dict__.get(name)
    if original is None or hasattr(original, _ORIGINAL_ATTR):
        return
    replacement = wrap(original)
    setattr(replacement, _ORIGINAL_ATTR, original)
    setattr(owner, name, replacement)


def restore(owner: Any, name: str) -> None:
    """Put back what :func:`replace` replaced. Idempotent."""
    original = getattr(owner.__dict__.get(name), _ORIGINAL_ATTR, None)
    if original is not None:
        setattr(owner, name, original)
