"""The credentials in the command line of an MCP server.

A server that is started by a command is known by its command line, and an
argument of it can be a credential: ``--header "Authorization: Bearer ..."``.
:func:`without_credentials` writes ``<redacted>`` in the place of each, for the
forms of a server's address that leave the process (``mcp_identity.py``).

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

__all__ = ["REDACTED", "REF", "WHITESPACE", "without_credentials"]

# All the identity algorithm calls whitespace. ``str.strip()`` and ``\s`` also
# take characters the other languages' versions do not.
WHITESPACE = " \t\n\v\f\r"

# A reference to an environment variable: ``${NAME}`` or
# ``${NAME:-default}``.
REF = r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}"
_REF_RE = re.compile(REF)
# One without a default, which would be a value.
_BARE_REF = r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\}"

# These are matched in a masked text, where no reference has a character that
# means something to them.
_WORD_RE = re.compile(f"[^{WHITESPACE}]+")
# The quote that opens a word, or what follows a "=" or a ":" in one.
_QUOTE_RE = re.compile(rf"([^{WHITESPACE}\"']*[=:])?(\\?[\"'])")

_LONG_OPTION_RE = re.compile(r"--[A-Za-z]")
_SHORT_OPTION_RE = re.compile(r"-[!-~]?")
_OPTION_RE = re.compile(r"(--?)([A-Za-z_][A-Za-z0-9_.-]*)")
_ASSIGNMENT_RE = re.compile(r"((?:--?)?)([A-Za-z_][A-Za-z0-9_.-]*)=")
# The argument after one of these is a command line.
_COMMAND_OPTION_RE = re.compile(r"-[A-Za-z]*c|/[cCkK]")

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
# The words of the schemes that stand before a token in a header.
_SCHEME = "bearer|basic|token|apikey"
_ANY_CASE = re.IGNORECASE | re.ASCII
_SCHEME_RE = re.compile(_SCHEME, _ANY_CASE)
# Values that are no values but references.
_KEPT_RE = re.compile(rf"(?:(?:{_SCHEME})[{WHITESPACE}]+)?(?:{_BARE_REF})+", _ANY_CASE)
_KEPT_USER_INFO_RE = re.compile(rf"(?:{_BARE_REF}|:)+")

# A scheme and its token wherever they stand in a text.
_TOKEN_RE = re.compile(
    rf"(?:^|[^A-Za-z0-9_-])(bearer|basic)[{WHITESPACE}]+\\?[\"']?"
    rf"([^{WHITESPACE}\"'\\,;{{}}()\[\]<>]+)",
    _ANY_CASE,
)
_URL_START_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_SCHEME_CHARACTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-")
_PORT_END_RE = re.compile(r":[0-9\0]*")

# What an option says about the argument after it.
_Takes = Literal["header", "host or header", "credential"]


# The policy is asked about a server before each request to it, in the caller's
# call, and a process connects to few servers, each read in up to four ways.
_KEPT_RESULTS = 64


@functools.lru_cache(maxsize=_KEPT_RESULTS)
def without_credentials(command: str | tuple[str, ...], *, references: bool) -> str | None:
    """``command`` with :data:`REDACTED` for each credential in it, its
    arguments joined by spaces, without the quotes of a text; None when that is
    the text already, or when it holds no credential.

    ``command`` is the program and its arguments, or a text of them. With
    ``references`` a credential that is given as ``${NAME}`` stays, as it is no
    value.

    The result read again gives itself, so a text copied from an event names
    the server the event is about.
    """
    result = None
    text = command if isinstance(command, str) else " ".join(command)
    if not isinstance(command, str) and (line := _rewritten(text, command, references)):
        # Read once as they are, which says where one with a space in it ends.
        result = text = line
    while line := _rewritten(text, _words(text), references):
        result = text = line
    return result


def _rewritten(text: str, words: Sequence[str], references: bool) -> str | None:
    """``text``, whose arguments are ``words``, as one reading writes it; None
    when it stays or they hold no credential."""
    line = _replaced(words, references)
    held = REDACTED in line or (references and REDACTED in _replaced(words, False))
    return line if held and line != text else None


def _mask(text: str) -> str:
    """Has the length of ``text``, so that a position in one is a position in
    the other, and nothing of a reference."""
    return _REF_RE.sub(lambda ref: "\0" * len(ref[0]), text)


def _words(text: str) -> list[str]:
    """The arguments in a text, without the quotes around them."""
    masked = _mask(text)
    words: list[str] = []
    # A quote that nothing closes is closed nowhere after it either.
    unclosed: set[str] = set()
    word = _WORD_RE.search(masked)
    while word:
        start, end = word.span()
        opened = _QUOTE_RE.match(masked, start)
        closed = -1
        if opened and opened[2] not in unclosed:
            closed = _closing(masked, opened[2], opened.end())
        if opened and closed >= 0:
            words.append(text[start : opened.start(2)] + text[opened.end() : closed])
            end = closed + len(opened[2])
        else:
            words.append(text[start:end])
            if opened:
                unclosed.add(opened[2])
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


def _replaced(words: Sequence[str], references: bool) -> str:
    """One reading of a command's arguments."""
    out: list[str] = []
    # Reversed, so that the words in an argument can be put in its place.
    rest = list(reversed(words))
    takes: _Takes | None = None
    line_follows = False
    while rest:
        word = rest.pop()
        whole = not (line_follows and _has_whitespace(word))
        found = _find(word, None if _is_option(word) else takes) if whole else None
        takes, line_follows = None, False
        if found:
            value, gap = found.value, ""
            if not value and rest and not _is_option(rest[-1]):
                value, gap = rest.pop(), " "
            if rest and _takes_next(value, found.what, rest[-1]):
                value = f"{value} {rest.pop()}"
            if value and not (references and _KEPT_RE.fullmatch(value)):
                value = REDACTED
            out.append(found.before + gap + value)
            continue
        if _has_whitespace(word) and (inner := _words(word)) != [word]:
            rest.extend(reversed(inner))
            continue
        if option := _OPTION_RE.fullmatch(word):
            takes = _taken_by(option[1], option[2])
        line_follows = _COMMAND_OPTION_RE.fullmatch(word) is not None
        out.append(word)
    line = _without_url_credentials(" ".join(out), references)
    return _without_tokens(line, references)


def _has_whitespace(text: str) -> bool:
    return any(character in WHITESPACE for character in text)


def _is_option(word: str) -> bool:
    """Whether an argument is an option, and so not the value of the one before
    it. A key can start with a ``-``, so what follows a single one is an option
    when it is one character, or when it takes a credential itself."""
    if _LONG_OPTION_RE.match(word) or word == "--" or _SHORT_OPTION_RE.fullmatch(word):
        return True
    option = _ASSIGNMENT_RE.match(word) or _OPTION_RE.fullmatch(word)
    return option is not None and option[1] == "-" and _taken_by("-", option[2]) is not None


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


def _find(word: str, takes: _Takes | None) -> _Found | None:
    """The credential in an argument, which ``takes`` says something about when
    it is an option's value."""
    if takes == "credential":
        if word and not _URL_START_RE.match(word):
            return _Found("", word, takes)
    elif takes is not None:
        header = _HEADER_RE.match(word)
        value = word[header.end() :] if header else ""
        port = takes == "host or header" and _PORT_RE.fullmatch(value)
        if header and not value.startswith("//") and not port:
            return _Found(header[0], value, "header")
    if assigned := _ASSIGNMENT_RE.match(word):
        found = _find(word[assigned.end() :], _taken_by(assigned[1], assigned[2]))
        if found:
            return found._replace(before=assigned[0] + found.before)
    return None


def _takes_next(value: str, what: _Takes, after: str) -> bool:
    """Whether a value is the word of a scheme alone, and the next argument its
    token."""
    if not _SCHEME_RE.fullmatch(value) or _is_option(after):
        return False
    return what == "header" or _is_token_of(value, after)


def _is_token_of(scheme: str, token: str) -> bool:
    """Whether ``token`` is what follows ``scheme`` outside a header. The word
    ``basic`` means other things too."""
    if scheme.lower() == "bearer":
        return not token.startswith("-") and not _URL_START_RE.match(token)
    return (
        scheme.lower() == "basic"
        and _BASE64_RE.fullmatch(token) is not None
        and b":" in base64.b64decode(token)
    )


def _without_tokens(text: str, references: bool) -> str:
    """Replace what follows ``Bearer`` or ``Basic``."""
    out: list[str] = []
    at = 0
    for match in _TOKEN_RE.finditer(_mask(text)):
        reference = _KEPT_RE.fullmatch(text[match.start(2) : match.end(2)])
        if not references if reference else _is_token_of(match[1], match[2]):
            out += text[at : match.start(2)], REDACTED
            at = match.end()
    return "".join(out) + text[at:]


def _without_url_credentials(text: str, references: bool) -> str:
    """Replace the user-info, the values of the query and the fragment of
    every URL."""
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
        out += text[at:start], _url_without_credentials(text[start:end], references)
        at = end
    return "".join(out) + text[at:]


def _url_without_credentials(rest: str, references: bool) -> str:
    """What follows the ``://`` of a URL."""
    masked = _mask(rest)
    path = _first_of(masked, "/?#")
    host = masked.rfind("@", 0, path) + 1
    if not host and not _may_end_in_a_port(masked[:path]):
        # A password that holds one of these, which ought to be escaped there.
        host = masked.rfind("@") + 1
        path = _first_of(masked, "/?#", host)
    query = _first_of(masked, "?#", path)
    fragment = _first_of(masked, "#", query)

    def shown(value: str, kept: re.Pattern[str] = _KEPT_RE) -> str:
        return value if not value or (references and kept.fullmatch(value)) else REDACTED

    out = shown(rest[: host - 1], _KEPT_USER_INFO_RE) + "@" if host else ""
    out += rest[host:query]
    start = query
    while start < fragment:
        # After the "?" or a "&".
        end = masked.find("&", start + 1, fragment)
        end = fragment if end < 0 else end
        value = (masked.find("=", start + 1, end) + 1) or start + 1
        out += rest[start:value] + shown(rest[value:end])
        start = end
    if fragment < len(rest):
        out += "#" + shown(rest[fragment + 1 :])
    return out


def _may_end_in_a_port(authority: str) -> bool:
    """Whether what follows the last colon of a masked authority can be a port,
    or there is no colon. An IPv6 address ends in a bracket."""
    colon = authority.rfind(":")
    after = authority[max(colon, 0) :]
    return colon < 0 or after.endswith("]") or _PORT_END_RE.fullmatch(after) is not None


def _first_of(text: str, characters: str, start: int = 0) -> int:
    """The position of the first of ``characters``, else the text's end."""
    found = (at for character in characters if (at := text.find(character, start)) >= 0)
    return min(found, default=len(text))
