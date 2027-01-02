"""The credentials in the command line of an MCP server.

A server that is started by a command is known by its command line, and an
argument of it can be a credential: ``--header "Authorization: Bearer ..."``.
:func:`read_command` writes ``<redacted>`` in the place of each, for the forms of
a server's address that leave the process (``mcp_identity.py``).

It follows one written rule (ARCHITECTURE.md, MCP Protection Policy > Identity
model, Credentials in a command). The other two implementations are
``plugin/hooks/scripts/mcp_command.mjs`` and ``api/mcpidentity/command.go``;
``contracts/mcp_command_vectors.json`` holds the cases all three pass.
"""

from __future__ import annotations

import base64
import functools
import re
from typing import TYPE_CHECKING, Literal, NamedTuple

from flightdeck_sensor.core.tool_capture import REDACTED

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["REDACTED", "REF", "WHITESPACE", "Reading", "is_too_long", "read_command"]

# All the identity algorithm calls whitespace. ``str.strip()`` and ``\s`` also
# take characters the other languages' versions do not.
WHITESPACE = " \t\n\v\f\r"

# A reference to an environment variable: ``${NAME}`` or
# ``${NAME:-default}``.
REF = r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}"
_REF_RE = re.compile(REF)
# One without a default, which would be a value.
_BARE_REF = r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\}"

# The bytes in UTF-8 that are read, of the command as it is given and as it is
# written. An MCP request waits for the rule, and a hook has ten seconds. It is the
# longest line that cmd.exe takes, and far more than a server needs.
_MAX_BYTES = 8192

# These are matched in a masked text, where no reference has a character that
# means something to them.
_WORD_RE = re.compile(f"[^{WHITESPACE}]+")
# The quote that opens a word, or what follows a "=" or a ":" in one.
_QUOTE_RE = re.compile(rf"([^{WHITESPACE}\"']*[=:])?(\\?[\"'])")
_SPACE_RE = re.compile(f"[{WHITESPACE}]")

_LONG_OPTION_RE = re.compile(r"--[A-Za-z]")
# "-", "-p", and "-skip-verify": a key that starts with a "-" has a capital or a
# digit in it.
_SHORT_OPTION_RE = re.compile(r"-(?:[!-~]|[a-z][a-z-]*)?")
_OPTION_RE = re.compile(r"(--?)([A-Za-z_][A-Za-z0-9_.-]*)")
_ASSIGNMENT_RE = re.compile(r"((?:--?)?)([A-Za-z_][A-Za-z0-9_.-]*)=")

# The argument after this option is a line for a shell, and one of these programs
# is a shell. cmd.exe makes one line of all that follow "/c".
_LINE_OPTION_RE = re.compile(r"-[A-Za-z]*c|-[Cc]ommand")
_SHELL_RE = re.compile(r"(?:\A|[/\\])(?:sh|bash|zsh|dash|ash|ksh|fish|pwsh|powershell)(?:\.exe)?\Z")
_CMD_OPTION_RE = re.compile(r"/[cCkK]")
# What ends a command in that line.
_CMD_SIGN_RE = re.compile(r"[&|]")

# The end of a name that says nothing of it: API_KEY_2.
_NAME_END = "0123456789-_."
_NAME_PARTS_RE = re.compile(r"[-_.]+|(?<=[a-z0-9])(?=[A-Z])")
_CREDENTIAL_WORDS = frozenset(
    ("key", "auth", "authorization", "pass", "pwd", "credential", "credentials")
    + ("bearer", "jwt", "pat", "cookie")
)
_CREDENTIAL_ENDINGS = ("token", "secret", "password", "passwd", "passphrase") + (
    "apikey",
    "accesskey",
    "secretkey",
    "privatekey",
)
_HEADER_WORDS = frozenset(("header", "headers"))

_HEADER_RE = re.compile(rf"[!#$%&'*+.^_`|~0-9A-Za-z-]+:[{WHITESPACE}]*")
_PORT_RE = re.compile(r"[0-9]{1,5}")
_BASE64_RE = re.compile(
    r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)"
)
_ANY_CASE = re.IGNORECASE | re.ASCII
# The words of the schemes that stand before a token in a header. By itself such a
# word is no credential.
_SCHEME = "bearer|basic|token|apikey"
_SCHEME_RE = re.compile(_SCHEME, _ANY_CASE)
# Values that are no values but references.
_KEPT_RE = re.compile(rf"(?:(?:{_SCHEME})[{WHITESPACE}]+)?(?:{_BARE_REF})+", _ANY_CASE)
_KEPT_USER_INFO_RE = re.compile(rf"(?:{_BARE_REF}|:)+")
# One in a line for a shell, with what ends a value there; and what follows the
# name in a reference with an empty default.
_KEPT_IN_LINE_RE = re.compile(
    rf"{_KEPT_RE.pattern}(?:$|[{WHITESPACE};&|()<>\"'`,\\])|-\}}", _ANY_CASE
)

# A scheme and its token wherever they stand in a text. A token has no "@", and
# what follows one can be a host.
_TOKEN_RE = re.compile(
    rf"(?:^|[^A-Za-z0-9_-])(bearer|basic)[{WHITESPACE}]+\\?[\"']?"
    rf"([^{WHITESPACE}\"'\\,;&|`{{}}()\[\]<>@]+)",
    _ANY_CASE,
)
# In an argument that is not read: what can be a name, and what stands between it
# and its value. No rule for quotes holds there, so they count for nothing.
_NAME_RE = re.compile(r"(-?)([A-Za-z0-9_.-]+)")
_BEFORE_VALUE_RE = re.compile(rf"[\"'\\]*[=:{WHITESPACE}][{WHITESPACE}\"'\\]*")

# What a parser of URLs finds a host in: ``https:host`` is one for a browser's.
# Base64 can start with two slashes.
_URL_RE = re.compile(
    r"[a-z][a-z0-9+.-]*://|(?:https?|wss?|ftp):|file:[/\\]{2}|//[a-z0-9+/]*[^a-z0-9+/=]",
    _ANY_CASE,
)
# What such a parser leaves out: these anywhere, and controls and spaces in front.
_BREAKS = {ord(character): None for character in "\t\n\r"}
_CONTROLS = "".join(map(chr, range(ord(" ") + 1)))
_SCHEME_CHARACTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-")
_PORT_END_RE = re.compile(r":[0-9\0]*")

# What the name of a program does not hold, as a text with a credential does.
_NO_PROGRAM_RE = re.compile(r"[\"'`=@?#&;|]")

# What an option says about the argument after it.
_Takes = Literal["header", "host or header", "credential"]


class Reading(NamedTuple):
    """What the rule makes of a command.

    ``line`` is the command with :data:`REDACTED` for each credential in it, its
    arguments joined by spaces, without the quotes of a text. None when that is
    the text already, or when it holds no credential.

    Without ``read`` the command is too long, or its credentials cannot be told
    from the rest. Then ``line`` is the program with :data:`REDACTED` for all its
    arguments, which may be shown and names no server.
    """

    line: str | None
    read: bool


class _UnreadError(Exception):
    """A command cannot be read."""


# The policy is asked about a server before each request to it, in the caller's
# call, and a process connects to few servers, each read in up to four ways.
_KEPT_RESULTS = 64


@functools.lru_cache(maxsize=_KEPT_RESULTS)
def read_command(command: str | tuple[str, ...], *, references: bool) -> Reading:
    """Find the credentials in ``command``: the program and its arguments, or a
    text of them. With ``references`` a credential that is given as ``${NAME}``
    stays, as it is no value.

    The result read again gives itself, so a text copied from an event names
    the server the event is about. Never raises: the callers let a call through
    when they fail.
    """
    try:
        return Reading(_without_credentials(command, references), read=True)
    except Exception:
        return Reading(_without_arguments(command), read=False)


def is_too_long(command: str | tuple[str, ...]) -> bool:
    """Whether a command has more bytes than are read."""
    text = command if isinstance(command, str) else " ".join(command)
    return len(text) > _MAX_BYTES or len(text.encode("utf-8", "surrogatepass")) > _MAX_BYTES


def _without_arguments(command: str | tuple[str, ...]) -> str:
    """The program, when its name holds nothing that looks like a credential."""
    first = _WORD_RE.search(command if isinstance(command, str) else " ".join(command))
    if first is None or _NO_PROGRAM_RE.search(first[0]):
        return REDACTED
    return f"{first[0]} {REDACTED}"


def _without_credentials(command: str | tuple[str, ...], references: bool) -> str | None:
    if is_too_long(command):
        raise _UnreadError
    is_text = isinstance(command, str)
    text = command if isinstance(command, str) else " ".join(command)
    reader = _Reader(references, is_text)
    line = reader.line(_words(text) if is_text else command)
    if is_text and not reader.held:
        return None
    # What is shown and what is stored is a text. Where more would be hidden in that
    # of the arguments, or otherwise, it does not say what they are.
    if is_too_long(line):
        raise _UnreadError
    again = _Reader(references, is_text=True).line(_words(line))
    if REDACTED in again and again != line:
        raise _UnreadError
    return line if line != text else None


def _mask(text: str) -> str:
    """Has the length of ``text``, so that a position in one is a position in
    the other, and nothing of a reference."""
    # What follows the last "}" holds none, and looking for one there takes long.
    end = text.rfind("}") + 1
    return _REF_RE.sub(lambda ref: "\0" * len(ref[0]), text[:end]) + text[end:]


def _words(text: str) -> list[str]:
    """The arguments in a text, without the quotes around them."""
    masked = _mask(text)
    words: list[str] = []
    # A quote that nothing closes is closed nowhere after it either.
    unclosed: set[str] = set()
    of_shell = False
    word = _WORD_RE.search(masked)
    while word:
        start, end = word.span()
        opened = _QUOTE_RE.match(masked, start, end)
        closed = -1
        if opened and opened[2] not in unclosed:
            closed = _closing(masked, opened[2], opened.end())
        if opened and closed >= 0:
            inside = text[opened.end() : closed]
            if opened[2] == '"':
                inside = inside.replace('\\"', '"')
            words.append(text[start : opened.start(2)] + inside)
            end = closed + len(opened[2])
        else:
            if of_shell and _LINE_OPTION_RE.fullmatch(words[-1]):
                end = len(text)  # an address has the line of a shell without quotes
            words.append(text[start:end])
            if opened:
                unclosed.add(opened[2])
        of_shell = of_shell or _SHELL_RE.search(words[-1]) is not None
        word = _WORD_RE.search(masked, end)
    return words


def _closing(text: str, quote: str, start: int) -> int:
    """Where the word that ``quote`` opened ends, or -1."""
    at = text.find(quote, start)
    while at >= 0:
        after = at + len(quote)
        escaped = len(quote) == 1 and text[at - 1] == "\\"
        if not escaped and (after == len(text) or text[after] in WHITESPACE):
            return at
        at = text.find(quote, at + 1)
    return -1


class _Found(NamedTuple):
    """A credential in an argument: what stands before it there, and whose
    value it is."""

    before: str
    value: str
    what: _Takes


class _Reader:
    """Reads a command's arguments."""

    def __init__(self, references: bool, is_text: bool) -> None:
        self.references = references
        # They are the words of a text, which does not say where one of them ends.
        self.is_text = is_text
        # Whether a credential was found, replaced or given by reference.
        self.held = False
        # Whether the argument is in what cmd.exe makes one line of.
        self.in_cmd = False

    def line(self, words: Sequence[str]) -> str:
        """The arguments, joined, with :data:`REDACTED` for each credential."""
        out: list[str] = []
        rest = list(reversed(words))
        takes: _Takes | None = None
        is_line = False
        while rest:
            word = rest.pop()
            spaced = _SPACE_RE.search(word) is not None
            if takes and _is_option(word):
                takes = None
            found = None if is_line else _find(word, takes, spaced)
            if found and found.what == "header":
                before, value = found.before, found.value
                # In a text without quotes it is the next word, or the next two.
                while (
                    self.is_text
                    and not spaced
                    and (not value or _SCHEME_RE.fullmatch(value))
                    and rest
                    and _may_be_a_value(rest[-1])
                ):
                    if value:
                        value = f"{value} {rest.pop()}"
                    else:
                        before, value = f"{before} ", rest.pop()
                out.append(before + self.shown(value))
            elif spaced or is_line or (found and self.is_kept(found.value)):
                if takes:
                    self.search_value(word, 0)
                self.search(word)
                out.append(word)
            elif found:
                out.append(found.before + self.shown(found.value))
            else:
                out.append(self.without_url_credentials(word))
            option = _OPTION_RE.fullmatch(word)
            takes = _taken_by(option[1], option[2]) if option else None
            is_line = _LINE_OPTION_RE.fullmatch(word) is not None
            self.in_cmd = self.in_cmd or _CMD_OPTION_RE.fullmatch(word) is not None
        text = " ".join(out)
        self.search_tokens(text)
        self.held = self.held or REDACTED in text
        return text

    def shown(self, value: str, kept: re.Pattern[str] = _KEPT_RE) -> str:
        """What is written for a credential."""
        if not value or _SCHEME_RE.fullmatch(value):
            return value
        self.held = True
        if self.references and kept.fullmatch(value):
            return value
        if self.in_cmd and _CMD_SIGN_RE.search(value):
            raise _UnreadError  # what follows it is another command
        return REDACTED

    def is_kept(self, text: str, at: int = 0) -> bool:
        """Whether a value in a line for a shell is a reference, whatever the
        line goes on with."""
        return self.references and _KEPT_IN_LINE_RE.match(text, at) is not None

    def search(self, text: str) -> None:
        """Look for a credential in an argument that is not read: a line for a
        shell, or any text with a space in it. It is kept as it is, so it may hold
        none, but by reference."""
        for name in _NAME_RE.finditer(text):
            takes = _taken_by(name[1], name[2])
            between = _BEFORE_VALUE_RE.match(text, name.end())
            if between and (takes or name[2].lower() == "basic"):
                at = between.end()
                if takes != "credential" and (header := _HEADER_RE.match(text, at)):
                    at = header.end()
                self.search_value(text, at)
        if self.without_url_credentials(text) != text:
            raise _UnreadError

    def search_value(self, text: str, at: int) -> None:
        """The same where a credential stands, if something does."""
        if at < len(text):
            self.held = True
            if not self.is_kept(text, at) and not (self.is_text and text.startswith(REDACTED, at)):
                raise _UnreadError

    def search_tokens(self, text: str) -> None:
        """The same for what follows ``Bearer`` or ``Basic`` as an argument of its
        own: it can be what runs, and no credential."""
        for match in _TOKEN_RE.finditer(_mask(text)):
            if self.is_kept(text, match.start(2)):
                self.held = True
            elif match[2].startswith("\0") or _is_token_of(match[1], match[2]):
                raise _UnreadError

    def without_url_credentials(self, text: str) -> str:
        """Replace the user-info, the values of the query and the fragment of
        every URL."""
        if "://" not in text:
            return text
        masked = _mask(text)
        out: list[str] = []
        at = 0
        while (colon := masked.find("://", at)) >= 0:
            start = colon + len("://")
            scheme = colon
            while scheme > at and masked[scheme - 1] in _SCHEME_CHARACTERS:
                scheme -= 1
            run = _WORD_RE.match(masked, start)
            end = run.end() if run else start
            quote = masked[scheme - 1] if scheme else ""
            if quote in ("'", '"') and (closed := masked.find(quote, start, end)) >= 0:
                end = closed
            out += text[at:start], self.url(text[start:end])
            at = end
        return "".join(out) + text[at:]

    def url(self, rest: str) -> str:
        """What follows the ``://`` of a URL. Every host that a parser can find in
        it stays."""
        masked = _mask(rest)
        # A "\\" ends the authority for a browser's parser and not for others.
        end = _first_of(masked, "/\\?#")
        out: list[str] = []
        host = 0
        while (sign := masked.find("@", host, end)) >= 0:
            # Some take the first "@" for the end of the user-info, so each stays.
            out += self.shown(rest[host:sign], _KEPT_USER_INFO_RE), "@"
            host = sign + 1
        password = _password_start(masked[host:end])
        sign = -1
        if host < end and masked.startswith("\\", end):
            sign = masked.rfind("@", end, _first_of(masked, "/?#", end))
        if sign < 0 and not host and password is not None:
            # A password that holds one of these, which ought to be escaped there.
            sign = masked.rfind("@", end)
        if sign >= 0:
            after = end if password is None else host + password
            out += rest[host:after], self.shown(rest[after:end], _KEPT_USER_INFO_RE)
            out += rest[end], self.shown(rest[end + 1 : sign], _KEPT_USER_INFO_RE), "@"
            host = sign + 1
        query = _first_of(masked, "?#", host)
        fragment = _first_of(masked, "#", query)
        out.append(rest[host:query])
        start = query
        while start < fragment:
            # After the "?" or a "&".
            end = masked.find("&", start + 1, fragment)
            end = fragment if end < 0 else end
            value = (masked.find("=", start + 1, end) + 1) or start + 1
            given = rest[value:end]
            if self.in_cmd and value == start + 1 > query + 1 and given not in ("", REDACTED):
                raise _UnreadError  # after the "&" it is a command
            out += rest[start:value], self.shown(given)
            start = end
        if fragment < len(rest):
            out += "#", self.shown(rest[fragment + 1 :])
        return "".join(out)


def _is_option(word: str) -> bool:
    """Whether an argument is an option, and so not the value of the one before
    it. A key can start with a ``-``, so what follows a single one is an option
    when it is one character or small letters only, when it has a value of its
    own, or when it takes a credential itself."""
    if not word.startswith("-"):
        return False
    if _LONG_OPTION_RE.match(word) or word == "--" or _SHORT_OPTION_RE.fullmatch(word):
        return True
    option = _ASSIGNMENT_RE.match(word)
    if option and word[option.end() :] not in ("", "="):
        return True  # and not the end of a Base64 text
    option = option or _OPTION_RE.fullmatch(word)
    return option is not None and _taken_by("-", option[2]) is not None


def _taken_by(dashes: str, name: str) -> _Takes | None:
    """What an option of this name takes, or a variable without ``dashes``
    holds."""
    if dashes == "-" and name == "H":
        return "host or header"
    words = [word.lower() for word in _NAME_PARTS_RE.split(name.rstrip(_NAME_END)) if word]
    if not words or (len(words) > 1 and words[0] == "no"):
        return None
    if words[-1] in _HEADER_WORDS:
        return "header"
    if words[-1] in _CREDENTIAL_WORDS or words[-1].endswith(_CREDENTIAL_ENDINGS):
        return "credential"
    return None


def _find(word: str, takes: _Takes | None, spaced: bool) -> _Found | None:
    """The credential in an argument, which ``takes`` says something about when
    it is an option's value. One with a space in it is read only as such a value,
    or behind the ``=`` of an option."""
    at = 0
    while True:
        if takes and at < len(word) and not _is_url(word[at:]):
            if takes == "credential":
                return _Found(word[:at], word[at:], takes)
            header = _HEADER_RE.match(word, at)
            if header and not (
                takes == "host or header" and _PORT_RE.fullmatch(word, header.end())
            ):
                return _Found(word[: header.end()], word[header.end() :], "header")
        # Behind the "=" of another option, or of a variable.
        assigned = _ASSIGNMENT_RE.match(word, at)
        if not assigned or (spaced and (at or not assigned[1])):
            return None
        at, takes = assigned.end(), _taken_by(assigned[1], assigned[2])


def _is_url(text: str) -> bool:
    """Whether a parser of URLs finds a host in a text."""
    return _URL_RE.match(text.translate(_BREAKS).lstrip(_CONTROLS)) is not None


def _may_be_a_value(word: str) -> bool:
    """Whether an argument can be the rest of the one before it. What says where
    a command connects or how it runs is none."""
    return not word.startswith("-") and not _is_url(word)


def _is_token_of(scheme: str, token: str) -> bool:
    """Whether ``token`` is what follows ``scheme`` outside a header. The word
    ``basic`` means other things too."""
    if scheme.lower() == "bearer":
        return _may_be_a_value(token)
    return (
        scheme.lower() == "basic"
        and _BASE64_RE.fullmatch(token) is not None
        and b":" in base64.b64decode(token)
    )


def _password_start(authority: str) -> int | None:
    """Where a password starts in a masked authority that ends in no port, which
    is behind the first colon after the host; else None. An IPv6 address is in
    brackets."""
    colon = authority.rfind(":")
    after = authority[max(colon, 0) :]
    if colon < 0 or after.endswith("]") or _PORT_END_RE.fullmatch(after):
        return None
    bracket = authority.find("]") if authority.startswith("[") else -1
    colon = authority.find(":", bracket + 1)
    return len(authority) if colon < 0 else colon + 1


def _first_of(text: str, characters: str, start: int = 0) -> int:
    """The position of the first of ``characters``, else the text's end."""
    found = (at for character in characters if (at := text.find(character, start)) >= 0)
    return min(found, default=len(text))
