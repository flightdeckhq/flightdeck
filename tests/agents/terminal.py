"""A coding agent of the sandbox in a pseudo-terminal, driven as a person
drives it: type, look at what is drawn, go on.

    terminal = Terminal(box, ["gemini"], env)
    terminal.shows("Type your message")
    terminal.line("first prompt")
    status, took = terminal.end()

For what an agent does only for a person: a question about a tool, a slash
command, Escape. Wait for what is drawn or for what the agent writes, never
for a time. Standard library only. Linux and macOS.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pty
import re
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from .sandbox import Sandbox

# Wide enough that nothing waited for is broken over two lines.
_ROWS, _COLUMNS = 50, 160
# Escape sequences: CSI, OSC and the two-character ones.
_ESCAPES = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_=>78])"
)
# How long any one thing on the screen may take, on a loaded machine.
SCREEN_LIMIT_SECS = 60.0
_LOOK_SECS = 0.05
# Gemini CLI takes an Enter that follows a key at once for part of a paste.
BEFORE_ENTER_SECS = 0.5
# A screen that nothing was drawn on for this long is done: Gemini CLI loses
# keys typed while it starts a session, and draws several times a second then.
SETTLED_SECS = 1.0


class Terminal:
    """A program of the sandbox in a pseudo-terminal. ``since`` is what it
    drew after the last key; a screen drawn again repeats its text."""

    def __init__(self, box: Sandbox, argv: Sequence[str], env: dict[str, str]) -> None:
        self._name = Path(argv[0]).name
        self._master, slave = pty.openpty()
        size = struct.pack("HHHH", _ROWS, _COLUMNS, 0, 0)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, size)
        try:
            self.process = box.start(
                argv,
                env={**env, "TERM": "xterm-256color"},
                stdin=slave,
                stdout=slave,
                stderr=slave,
            )
        finally:
            os.close(slave)
        self._drawn = b""
        self._drawn_at = time.monotonic()
        self._mark = 0
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        # Linux ends a terminal nobody holds any more with EIO.
        with contextlib.suppress(OSError):
            while chunk := os.read(self._master, 65536):
                self._drawn += chunk
                self._drawn_at = time.monotonic()

    @property
    def since(self) -> str:
        return _ESCAPES.sub("", self._drawn[self._mark :].decode(errors="replace"))

    def wait(self, what: str, seen: Callable[[], bool]) -> float:
        """Wait until ``seen``; how long it took."""
        started = time.monotonic()
        while not seen():
            if time.monotonic() - started > SCREEN_LIMIT_SECS:
                raise SystemExit(f"no {what} on the terminal: {self.since[-3000:]}")
            if self.process.poll() is not None and not seen():
                raise SystemExit(
                    f"{self._name} ended before {what}: {self.since[-3000:]}"
                )
            time.sleep(_LOOK_SECS)
        return time.monotonic() - started

    def shows(self, text: str) -> float:
        return self.wait(repr(text), lambda: text in self.since)

    def key(self, keys: str) -> None:
        self._mark = len(self._drawn)
        os.write(self._master, keys.encode())

    def line(self, text: str) -> None:
        """Type a line and send it, once the screen is at rest."""
        self.wait("rest", lambda: time.monotonic() - self._drawn_at >= SETTLED_SECS)
        self.key(text)
        self.shows(text)
        time.sleep(BEFORE_ENTER_SECS)
        self.key("\r")

    def end(self) -> tuple[int, float]:
        """Wait for the program's end: its exit status, how long it took."""
        started = time.monotonic()
        try:
            status = self.process.wait(SCREEN_LIMIT_SECS)
        except subprocess.TimeoutExpired:
            raise SystemExit(f"{self._name} goes on: {self.since[-3000:]}") from None
        took = time.monotonic() - started
        self._reader.join(SCREEN_LIMIT_SECS)
        os.close(self._master)
        return status, took
