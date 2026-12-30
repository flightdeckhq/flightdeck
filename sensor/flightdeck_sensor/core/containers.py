"""Reading a dict that other code may change meanwhile.

A call's arguments and a provider's response belong to the application
and to the provider's SDK, and other threads of theirs can write into them
while the sensor reads them: litellm's logging thread adds an entry to the
``metadata`` a caller passed, after the call has returned. A ``for`` loop
over such a dict lets other threads run between two entries, and raises
``RuntimeError`` when one of them added or removed an entry.

So the sensor copies the entries it needs in one step that no other code
can interrupt, and walks the copy. For a reader that needs no keys,
``list(value.values())`` is such a step. ``list(value.items())`` is not:
it allocates a tuple per entry, and on Python 3.11 an allocation can run
the garbage collector in the middle of it, and with it a finalizer and
other threads.
"""

from __future__ import annotations

from typing import Any


def dict_copy(value: dict[Any, Any]) -> dict[Any, Any]:
    """The entries ``value`` holds now, as a plain dict of the sensor's own.

    Copying a dict is one call into the interpreter that runs no Python
    code, a key's ``__hash__`` and ``__eq__`` included. With the GIL no
    other thread runs before it returns; without it (a free-threaded
    build) the copy holds the dict's own lock, which every write takes. A
    subclass that iterates its own way (``OrderedDict``) is copied that
    way, in its order."""
    return value.copy() if type(value) is dict else dict(value)
