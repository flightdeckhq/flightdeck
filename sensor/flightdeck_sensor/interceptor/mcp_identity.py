"""MCP server identity: the match and shown forms, and the fingerprint.

The MCP Protection Policy gates which Model Context Protocol servers an
agent may talk to, so it needs one text that stands for "the same server"
across agents, hosts and configuration files. This module computes it.

It follows one written algorithm (ARCHITECTURE.md, MCP Protection Policy >
Identity model) rather than ``urllib.parse``, because the URL parsers of
Python, Node and Go read some URLs differently and a policy entry must
mean one server everywhere. The other two implementations are
``plugin/hooks/scripts/mcp_identity.mjs`` and ``api/mcpidentity`` (Go);
``contracts/mcp_identity_vectors.json`` holds the cases all three pass.

A server's address may hold references to environment variables, and
their values can be secrets. The **match form** has them expanded and is
for deciding, in memory. The **shown form** leaves them as ``${NAME}``, has
``<redacted>`` for a credential among a command's arguments
(``mcp_command.py``) and is the one that may leave the process.

Pure stdlib. Ships in the core wheel unconditionally: it does NOT depend
on the optional ``[mcp]`` extra.
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Literal, TypeAlias

from flightdeck_sensor.interceptor.mcp_command import (
    REDACTED,
    REF,
    WHITESPACE,
    is_too_long,
    read_command,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "UNNAMED_SERVER",
    "Address",
    "Kind",
    "entry_may_be_url",
    "entry_texts",
    "expanded",
    "fingerprint",
    "fingerprint_short",
    "match_form",
    "replaced_form",
    "shown_form",
    "unidentified",
]

# What a text is: ``url`` came from a field that holds a server's URL,
# ``command`` is a stdio server's command line, ``entry`` is a policy entry
# or a text whose caller does not know. A command is never read as a URL: a
# program whose name reads like one must not borrow that URL's entry.
Kind = Literal["url", "command", "entry"]

# A server's address as it was given: a text, or a command and its arguments.
# These say where an argument with a space in it ends, which their text does
# not.
Address: TypeAlias = str | tuple[str, ...]

_NAMED_PREFIX = "named://"
_STDIO_PREFIX = "stdio://"
_UNREADABLE_PREFIX = _NAMED_PREFIX + "unreadable/"
_UNIDENTIFIED_PREFIX = _NAMED_PREFIX + "unidentified/"
# Stands for the name of a server that reports none.
UNNAMED_SERVER = "unnamed"

_WHITESPACE_RUN_RE = re.compile(f"[{WHITESPACE}]+")

_REF_RE = re.compile(REF)
# What a command expands: a reference, or a bare ``$NAME``.
_COMMAND_VAR_RE = re.compile(REF + r"|\$([A-Za-z_][A-Za-z0-9_]*)")

_SCHEME = "[hH][tT][tT][pP][sS]?|[wW][sS][sS]?"
_URL_SCHEME_RE = re.compile(f"(?:{_SCHEME}):")
_URL_RE = re.compile(rf"({_SCHEME})://([^/\\?#]+)([^?#]*)")
_HOST_PORT_RE = re.compile(r"(\[[^\]]*\]|[^:]*)(?::([0-9]*))?")
_HOST_RE = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")
_NUMBER_RE = re.compile(r"[0-9]+|0x[0-9a-f]*")
_OCTET_RE = re.compile(r"0|[1-9][0-9]{0,2}")
_IPV6_CHARS_RE = re.compile(r"[0-9a-f:.]+")
_IPV6_GROUP_RE = re.compile(r"[0-9a-f]{1,4}")
_ESCAPE_RE = re.compile(rb"%[0-9A-Fa-f]{2}")
_CONTROL_OR_BACKSLASH_RE = re.compile(r"[\x00-\x1f\x7f\\]")

# Replaces a reference where a text is searched for the characters that
# delimit a URL's parts. A URL holding a real NUL is refused before the
# mask is read.
_MASK = "\0"
# The start of a masked URL that holds references: what may be a scheme,
# its colon and the slashes after it.
_MASKED_START_RE = re.compile(r"([A-Za-z\0]*)(:?)(/*)")
_MASKED_SCHEME_RE = re.compile(r"[A-Za-z\0]*://")

# A host in Unicode, with a port or without.
_UNICODE_HOST_RE = re.compile(r"([^:]*[^\x00-\x7f][^:]*)(:[0-9]+)?")
# An address with a port, without brackets.
_BARE_IPV6_PORT_RE = re.compile(r"(.*):([0-9]+)")

_DEFAULT_PORTS = {"http": "80", "ws": "80", "https": "443", "wss": "443"}
_MAX_PORT = 65535
_IPV6_GROUPS = 8

_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
# What a URL path may hold as it is (RFC 3986), escapes aside.
_PATH_BYTES = _UNRESERVED | frozenset(b"!$&'()*+,;=:@/")


def match_form(address: Address, kind: Kind, env: Mapping[str, str] | None) -> str | None:
    """The form two servers are compared in, references expanded from *env*.
    With no *env* nothing is expanded: the text is what a connection was
    opened with, and what looks like a reference in it is not one.

    ``None`` is a URL that cannot be read for certain, or whose shown form
    would name another server: it is no server's address and matches no
    entry.

    The result can hold the value of a secret variable, or a credential that
    a command was given. It must not be sent, logged or stored;
    :func:`shown_form` is for that.
    """
    text = (address if isinstance(address, str) else " ".join(address)).strip(WHITESPACE)
    if kind == "entry":
        if _lower(text[: len(_NAMED_PREFIX)]) == _NAMED_PREFIX:
            return _canonical_named(text)
        text = _entry_address(text)[0]
    if kind != "command":
        expanded = _expand(_REF_RE, text, env).strip(WHITESPACE)
        if kind == "url" or _URL_SCHEME_RE.match(expanded):
            form = _canonical_url(expanded)
            return None if _shown_as_another(text, form, env) else form
    form = _canonical_command(_expand(_COMMAND_VAR_RE, text, env))
    # An entry without its credentials names a server by its replaced form.
    return replaced_form(form, None) or form if kind == "entry" and REDACTED in form else form


def replaced_form(command: Address, env: Mapping[str, str] | None) -> str | None:
    """The match form of a command with ``<redacted>`` for each credential in
    it, also for one that a reference stands for. ``None`` for a command that
    holds none, and for one that cannot be read, which is known by its match form
    alone."""
    if is_too_long(command):
        return None  # not expanded to find that out, which can take long by itself
    if isinstance(command, str):
        command = _drop_stdio_prefix(_expand(_COMMAND_VAR_RE, command, env).strip(WHITESPACE))
    else:
        command = tuple(_expand(_COMMAND_VAR_RE, argument, env) for argument in command)
    line, read = read_command(command, references=False)
    return _canonical_command(line) if line is not None and read else None


def shown_form(
    address: Address, kind: Kind, server_name: str, env: Mapping[str, str] | None = None
) -> str:
    """The form that may leave the process.

    A reference stays ``${NAME}``, its default left out. A URL that cannot
    be read becomes ``named://unreadable/<server_name>``, since its text may
    hold a password. In a command ``<redacted>`` stands for each credential, and
    for all arguments of one that cannot be read.

    *env* is what the references stand for, where they are expanded. Its
    values are never in the result: they only tell whether the result, its
    references expanded, would name another server than the one connected
    to, and such a URL counts as one that cannot be read.
    """
    if not isinstance(address, str):
        return _shown_command(tuple(map(_hide_defaults, address)))
    text = address.strip(WHITESPACE)
    if kind == "entry":
        if _lower(text[: len(_NAMED_PREFIX)]) == _NAMED_PREFIX:
            return _canonical_named(text)
        text, readable = _entry_address(text)
        if not readable:
            return _unreadable(server_name)
    if kind == "url" or (kind == "entry" and _reads_as_url(text)):
        form = _url_keeping_references(text)
        if form is None:
            return _unreadable(server_name)
        read = _canonical_url(_expand(_REF_RE, text, env).strip(WHITESPACE))
        if _shown_as_another(text, read, env):
            return _unreadable(server_name)
        return _hide_defaults(form)
    return _shown_command(_drop_stdio_prefix(_hide_defaults(text)))


def entry_texts(stored: str) -> list[str]:
    """The texts a stored policy entry is read as, one for each server it
    can name.

    That is the entry itself, unless version 0.11 or earlier stored it with
    a host that no URL has: an IPv6 address without its brackets, whose last
    group may be a port, or an international name in Unicode. Only an entry
    is read this way, never a server's address.
    """
    text = _drop_stdio_prefix(stored.strip(WHITESPACE))
    parts = _URL_RE.match(text)
    if parts is None or _REF_RE.search(parts[2]):
        return [stored]
    before, after = f"{parts[1]}://", text[parts.end(2) :]
    hosts = _older_hosts(parts[2].rpartition("@")[2])
    return [before + host + after for host in hosts] or [stored]


def unidentified(server_name: str) -> str:
    """The address, an ``entry``, of a server with no URL or command."""
    return _UNIDENTIFIED_PREFIX + (_collapse(server_name) or UNNAMED_SERVER)


def entry_may_be_url(text: str, env: Mapping[str, str]) -> bool:
    """Whether a policy entry is a URL, or could be one if its first
    reference, not set in *env*, held one or the rest of its scheme."""
    text = text.strip(WHITESPACE)
    if _lower(text[: len(_NAMED_PREFIX)]) == _NAMED_PREFIX:
        return False
    text = _expand(_REF_RE, _drop_stdio_prefix(text), env).strip(WHITESPACE)
    if _URL_SCHEME_RE.match(text):
        return True
    unset = _REF_RE.search(text)
    return unset is not None and _starts_a_scheme(text[: unset.start()])


def fingerprint(canonical_url: str, name: str) -> str:
    """Full 64-character hex SHA-256 of ``canonical_url + 0x00 + name``.

    The 0x00 separator prevents collisions between
    ``("https://a.com", "bservice")`` and
    ``("https://a.combservice", "")`` — without a non-printable
    separator a plain concatenation hash collides on those.
    """
    if not isinstance(canonical_url, str):
        raise TypeError("canonical_url must be str")
    if not isinstance(name, str):
        raise TypeError("name must be str")

    payload = (canonical_url + "\0" + name).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def fingerprint_short(canonical_url: str, name: str) -> str:
    """First 16 hex characters of :func:`fingerprint` — the display
    fingerprint surfaced in the dashboard and in policy entries.
    """
    return fingerprint(canonical_url, name)[:16]


# ----- Text ----------------------------------------------------------


def _collapse(text: str) -> str:
    return _WHITESPACE_RUN_RE.sub(" ", text).strip(WHITESPACE)


def _lower(text: str) -> str:
    """Lowercase A to Z and nothing else."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def _drop_stdio_prefix(text: str) -> str:
    """Drop every leading ``stdio://``, so that reading a form again gives
    the same form."""
    while _lower(text[: len(_STDIO_PREFIX)]) == _STDIO_PREFIX:
        text = text[len(_STDIO_PREFIX) :].strip(WHITESPACE)
    return text


def _expand(pattern: re.Pattern[str], text: str, env: Mapping[str, str] | None) -> str:
    """Replace what *pattern* finds with its value in *env*, else with its
    default, else leave it. A value is not expanded again. ``None`` for
    *env* leaves the text alone."""
    if env is None:
        return text

    def value_of(match: re.Match[str]) -> str:
        name = match[1] or match[4]  # a bare $NAME
        value = env.get(name)
        if value is not None:
            return value
        return match[3] if match[2] is not None else match[0]

    return pattern.sub(value_of, text)


def expanded(text: str, env: Mapping[str, str]) -> str:
    """A server's URL, or the value of a header sent to it, with its references
    expanded."""
    return _expand(_REF_RE, text, env)


def _hide_defaults(text: str) -> str:
    """Write every reference as ``${NAME}``."""
    return _REF_RE.sub(r"${\1}", text)


def _entry_address(text: str) -> tuple[str, bool]:
    """An entry's text without its ``stdio://`` prefixes, and whether it can
    be read. One that could be a URL loses what it would lose as one: a
    query, a fragment and a user-info can hold a password. It cannot be read
    when the user-info cannot be told from the rest."""
    text = _drop_stdio_prefix(text)
    if _reads_as_url(text) or not _could_be_url(text):
        return text, True
    form = _url_keeping_references(text)
    return (text, False) if form is None else (form, True)


# ----- Addresses that are not URLs -------------------------------------


def _unreadable(server_name: str) -> str:
    return _UNREADABLE_PREFIX + (_collapse(server_name) or UNNAMED_SERVER)


def _canonical_named(text: str) -> str:
    authority, _, name = text[len(_NAMED_PREFIX) :].partition("/")
    return f"{_NAMED_PREFIX}{_lower(authority)}/{_collapse(name)}"


def _canonical_command(text: str) -> str:
    return _STDIO_PREFIX + _collapse(_drop_stdio_prefix(text.strip(WHITESPACE)))


def _shown_command(command: Address) -> str:
    line, _ = read_command(command, references=True)
    if line is None:
        line = command if isinstance(command, str) else " ".join(command)
    return _canonical_command(line)


# ----- URLs ------------------------------------------------------------


def _reads_as_url(text: str) -> bool:
    """Whether an entry's text is a URL as far as the text alone says, its
    references standing for their defaults."""
    return _URL_SCHEME_RE.match(_expand(_REF_RE, text, {}).strip(WHITESPACE)) is not None


def _could_be_url(text: str) -> bool:
    """Whether an entry's text is a URL where its first reference holds one,
    or the rest of its scheme, whatever its default is. A text with a space
    or a backslash is a command, unless ``://`` follows the scheme: a path of
    Windows starts with a reference too."""
    first = _REF_RE.search(text)
    if first is None or not _starts_a_scheme(text[: first.start()]):
        return False
    masked = _mask_references(text)
    if _MASKED_SCHEME_RE.match(masked):
        return True
    return "\\" not in masked and not _WHITESPACE_RUN_RE.search(masked)


def _starts_a_scheme(text: str) -> bool:
    return any(scheme.startswith(_lower(text)) for scheme in _DEFAULT_PORTS)


def _mask_references(text: str) -> str:
    """Has the length of *text*, so that a position in one is a position in
    the other."""
    return _REF_RE.sub(lambda ref: _MASK * len(ref[0]), text)


def _shown_as_another(text: str, form: str | None, env: Mapping[str, str] | None) -> bool:
    """Whether the shown form of a URL that is read as *form* names another
    server, once the references left in it are expanded too. A value in the
    user-info can end the authority:
    ``https://evil.example${SHELL}@h.example/${TENANT}`` connects to
    evil.example. Without an *env* nothing is expanded, so no value can."""
    if env is None or not _REF_RE.search(text):
        return False
    shown = _url_keeping_references(text)
    if shown is None:
        return True
    return _canonical_url(_expand(_REF_RE, shown, env).strip(WHITESPACE)) != form


def _url_keeping_references(text: str) -> str | None:
    """Drop the query, the fragment and the user-info of a URL whose
    references are not expanded, and canonicalise what does not depend on
    them. ``None`` when no value of the references makes it readable."""
    if not _REF_RE.search(text):
        return _canonical_url(text)
    masked = _mask_references(text)
    end = _first_of(masked, "?#")
    # A space the query followed is part of the path; a form must not end in
    # one, or reading it again would trim it.
    kept = len(masked[:end].rstrip(" "))
    escaped = "%20" * (end - kept)
    text, masked = text[:kept] + escaped, masked[:kept] + escaped
    if _CONTROL_OR_BACKSLASH_RE.search(_REF_RE.sub("", text)):
        return None

    start = _MASKED_START_RE.match(masked)
    if start is None:  # pragma: no cover - the pattern matches the empty string
        return None
    scheme, colon, slashes = start[1], start[2], start[3]
    authority_start = 0
    if colon and slashes == "//":
        authority_start = start.end()
    elif _MASK not in scheme or (colon and slashes):
        return None
    slash = masked.find("/", authority_start)
    authority_end = len(text) if slash < 0 else slash
    host_start = max(masked.rfind("@", authority_start, authority_end) + 1, authority_start)
    if authority_start and host_start == authority_end:
        return None
    if not authority_start and host_start:
        # The reference it starts with may hold the scheme as well as the
        # user-info, so the user-info cannot be cut off for certain.
        return None
    before = text[:authority_start]
    authority = text[host_start:authority_end]
    path = text[authority_end:]

    if not authority_start or _REF_RE.search(before):
        return before + authority + path
    if not _URL_SCHEME_RE.match(before):
        return None
    if _REF_RE.search(authority):
        return _lower(before) + authority + path
    if not _REF_RE.search(path):
        return _canonical_url(before + authority + path)
    origin = _canonical_url(before + authority)
    return None if origin is None else origin + path


def _first_of(text: str, characters: str) -> int:
    """The position of the first of *characters* in *text*, else its end."""
    return min((at for c in characters if (at := text.find(c)) >= 0), default=len(text))


def _canonical_url(text: str) -> str | None:
    """Read a URL without references strictly. ``None`` for anything that
    common parsers may read differently."""
    if _CONTROL_OR_BACKSLASH_RE.search(text[: _first_of(text, "?#")]):
        return None
    parts = _URL_RE.match(text)
    if parts is None:
        return None
    scheme = _lower(parts[1])
    host_port = _HOST_PORT_RE.fullmatch(parts[2].rpartition("@")[2])
    if host_port is None:
        return None
    host = _canonical_host(host_port[1])
    port = _canonical_port(host_port[2] or "", scheme)
    if host is None or port is None:
        return None
    return f"{scheme}://{host}{port}{_canonical_path(parts[3])}"


def _canonical_port(digits: str, scheme: str) -> str | None:
    """``:<port>``, or nothing for the scheme's default."""
    if not digits:
        return ""
    digits = digits.lstrip("0") or "0"
    # The length first: int() refuses a very long number.
    if len(digits) > len(str(_MAX_PORT)) or int(digits) > _MAX_PORT:
        return None
    return "" if digits == _DEFAULT_PORTS[scheme] else f":{digits}"


def _canonical_host(host: str) -> str | None:
    host = _lower(host)
    if host.startswith("[") and host.endswith("]"):
        return _canonical_ipv6(host[1:-1])
    host = host.removesuffix(".")
    if not _HOST_RE.fullmatch(host):
        return None
    labels = host.split(".")
    # Browsers' parsers read 127.1 and 0x7f000001 as 127.0.0.1, others as a
    # name.
    if _NUMBER_RE.fullmatch(labels[-1]) and _ipv4_octets(labels) is None:
        return None
    return host


def _ipv4_octets(labels: list[str]) -> tuple[int, int, int, int] | None:
    if len(labels) != 4 or not all(_OCTET_RE.fullmatch(x) and int(x) <= 255 for x in labels):
        return None
    return int(labels[0]), int(labels[1]), int(labels[2]), int(labels[3])


def _canonical_ipv6(address: str) -> str | None:
    """An address in its short form: no leading zeros, the first longest
    run of two or more zero groups as ``::``."""
    if not _IPV6_CHARS_RE.fullmatch(address):
        return None
    if "." in address:
        head, _, tail = address.rpartition(":")
        octets = _ipv4_octets(tail.split("."))
        if not head or octets is None:
            return None
        a, b, c, d = octets
        address = f"{head}:{a << 8 | b:x}:{c << 8 | d:x}"
    if address.count("::") > 1 or ":::" in address:
        return None
    before, short, after = address.partition("::")
    groups = before.split(":") if before else []
    if short:
        tail_groups = after.split(":") if after else []
        missing = _IPV6_GROUPS - len(groups) - len(tail_groups)
        if missing < 1:
            return None
        groups += ["0"] * missing + tail_groups
    if len(groups) != _IPV6_GROUPS or not all(_IPV6_GROUP_RE.fullmatch(g) for g in groups):
        return None
    groups = [g.lstrip("0") or "0" for g in groups]
    run_start, run_length, at = -1, 1, 0
    while at < _IPV6_GROUPS:
        end = at
        while end < _IPV6_GROUPS and groups[end] == "0":
            end += 1
        if end - at > run_length:
            run_start, run_length = at, end - at
        at = max(end, at + 1)
    if run_start < 0:
        return f"[{':'.join(groups)}]"
    return f"[{':'.join(groups[:run_start])}::{':'.join(groups[run_start + run_length :])}]"


def _older_hosts(host_port: str) -> list[str]:
    """The hosts, each with its port, that one written as version 0.11 and
    earlier stored it stands for; none for any other."""
    if parts := _UNICODE_HOST_RE.fullmatch(host_port):
        # As they are: characters are not mapped to others.
        labels = (
            label if label.isascii() else "xn--" + label.encode("punycode").decode("ascii")
            for label in parts[1].split(".")
        )
        return [".".join(labels) + (parts[2] or "")]
    hosts = []
    parts = _BARE_IPV6_PORT_RE.fullmatch(host_port)
    if parts and _canonical_ipv6(_lower(parts[1])):
        hosts.append(f"[{parts[1]}]:{parts[2]}")
    if _canonical_ipv6(_lower(host_port)):
        hosts.append(f"[{host_port}]")
    return hosts


def _canonical_path(path: str) -> str:
    """Decode the escapes that change nothing, escape the bytes a path may
    not hold and resolve dot segments. A ``%`` that starts no escape is one
    of those bytes: kept, it could form a new escape with what follows."""
    # A lone surrogate, which JSON can carry, becomes U+FFFD.
    raw = path.encode("utf-16", "surrogatepass").decode("utf-16", "replace").encode("utf-8")
    out: list[str] = []
    at = 0
    while at < len(raw):
        byte = raw[at]
        allowed = _PATH_BYTES
        if _ESCAPE_RE.match(raw, at):
            byte = int(raw[at + 1 : at + 3], 16)
            allowed = _UNRESERVED
            at += 2
        out.append(chr(byte) if byte in allowed else f"%{byte:02X}")
        at += 1
    segments = "".join(out).split("/")[1:]
    kept: list[str] = []
    for index, segment in enumerate(segments):
        if segment not in (".", ".."):
            kept.append(segment)
            continue
        if segment == ".." and kept:
            kept.pop()
        if index == len(segments) - 1:
            kept.append("")
    resolved = "/" + "/".join(kept)
    return "" if resolved == "/" else resolved
