"""Keeps the credentials of hosted tools out of captured content.

A request can hand its provider a credential so that a tool the provider
runs can reach something: an MCP server's token and headers, the key of a
search API, a secret for a domain a container may call. Content capture
stores a request as the provider received it, except for these
(ARCHITECTURE.md, Content Capture > Credentials for hosted tools).

:func:`without_tool_credentials` is the one place that takes them out. It
works on the content of a call, as it is about to be put on an event, and
changes nothing it is given: the arguments are the caller's and the
response can be the object the caller gets.

A provider can quote a request in the text of an error, which is stored too.
:func:`credentials_given` collects what a call's arguments give, and
:meth:`Credentials.taken_out_of` takes it out of such a text.

That text can come back in a later call, as the result of a tool or in what a
user says, and nothing in that call's arguments names the credential then. So
what is found here is remembered in this process, and
:func:`without_earlier_credentials` takes it out of every event that is sent. So
is what an application gives an MCP server that it connects to itself
(interceptor/mcp.py) or has Claude Code connect to (interceptor/
claude_agent_sdk.py), whose errors and answers can quote it in the same way.

Where they stand is written down below as the shape of the JSON that leads
to them. A field counts only there, whatever it is called elsewhere: a
function's parameters can have any name.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import numbers
import re
from base64 import b64decode, b64encode
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any, TypeAlias
from urllib.parse import quote, quote_plus, unquote, unquote_plus

from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor.mcp_identity import shown_form

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

_log = logging.getLogger("flightdeck_sensor.interceptor.tool_credentials")

# ----- what is stored in a field's place ------------------------------------


def _hidden(value: Any, _name: str = "") -> str | None:
    """What stands for a credential. Null is none, and says so."""
    return None if value is None else REDACTED


def _header_values(value: Any, _name: str = "") -> Any:
    """Headers with every value replaced, since a key can be in any of them:
    a map, or a list of maps. Anything else is replaced whole."""
    if isinstance(value, dict):
        return {key: _hidden(item) for key, item in dict_copy(value).items()}
    if isinstance(value, (list, tuple)) and all(isinstance(item, dict) for item in value):
        return [_header_values(item) for item in value]
    return _hidden(value)


# How litellm's own MCP gateway is named in a URL's place, with the servers
# asked for (``litellm_proxy/mcp/<names>``). Any other text that is no URL could
# be a key put there by mistake.
_LITELLM_GATEWAY_RE = re.compile(r"litellm_proxy(/[\w.,-]+)*/?", re.ASCII)


def _address(value: Any, name: str) -> Any:
    """The URL a tool connects to, for the MCP server called ``name``, as it
    may be stored: it can hold a password, or a key in its query."""
    if not isinstance(value, str):
        return _hidden(value)
    return value if _LITELLM_GATEWAY_RE.fullmatch(value) else shown_form(value, "url", name)


# ----- where the fields are ---------------------------------------------------

# A field's name leads to what replaces its value, or to the fields inside it:
# of the dict it holds, or of each dict in the list it holds. The names are
# compared bare (see _bare): Gemini's API takes both snake and camel case, and
# google-genai 3.9 mixes them in one request; and a name in other capitals is an
# easy mistake, which a server can let pass and an error can quote.
Fields: TypeAlias = "dict[str, Fields | Callable[[Any, str], Any]]"


def _bare(name: Any) -> str:
    """A name without capitals, ``_`` and ``-``; empty for what is none."""
    return name.replace("_", "").replace("-", "").lower() if isinstance(name, str) else ""


def _by_bare_name(fields: Fields) -> Fields:
    """``fields``, and those inside them, under their bare names. The very same
    dict when they are already: some are told apart by which one they are."""
    bare = {
        _bare(name): _by_bare_name(field) if isinstance(field, dict) else field
        for name, field in fields.items()
    }
    return fields if all(bare.get(name) is field for name, field in fields.items()) else bare


_MCP_SERVER: Fields = _by_bare_name(
    {
        "authorization": _hidden,
        "authorization_token": _hidden,
        "headers": _header_values,
        "server_url": _address,
        "url": _address,
    }
)
# The ``type`` of a ``tools`` entry that names an MCP server: OpenAI's, the
# Gemini Interactions API's, and that of Anthropic's ``mcp_servers``, which
# litellm takes among its ``tools``.
_MCP_SERVER_TYPES = frozenset(map(_bare, ("mcp", "mcp_server", "url")))

# OpenAI's container, for its code interpreter and its shell.
_CONTAINER: Fields = _by_bare_name({"network_policy": {"domain_secrets": {"value": _hidden}}})
_SEARCH: Fields = _by_bare_name({"api_key": _hidden})
_API_KEY: Fields = _by_bare_name({"api_key_string": _hidden})
_GOOGLE_AUTH: Fields = _by_bare_name(
    {
        "api_key": _hidden,
        "api_key_config": _API_KEY,
        "oauth_config": {"access_token": _hidden},
        "oidc_config": {"id_token": _hidden},
    }
)
# An entry of ``tools`` that is no MCP server.
_TOOL: Fields = _by_bare_name(
    {
        "container": _CONTAINER,
        "environment": _CONTAINER,
        "mcp_servers": {"streamable_http_transport": _MCP_SERVER},
        "exa_ai_search": _SEARCH,
        "parallel_ai_search": _SEARCH,
        "exa_ai_search_config": _SEARCH,
        "parallel_ai_search_config": _SEARCH,
        "google_maps": {"auth_config": _GOOGLE_AUTH},
        "retrieval": {
            "external_api": {
                "api_auth": {"api_key_config": _API_KEY},
                "auth_config": _GOOGLE_AUTH,
                "endpoint": _address,
            }
        },
    }
)
# An item of a conversation: OpenAI's ``additional_tools`` and
# ``tool_search_output`` and Gemini's ``system_input`` list tools.
_ITEM: Fields = _by_bare_name({"tools": _TOOL, "added_tools": _TOOL, "removed_tools": _TOOL})
_ALLOWLIST: Fields = _by_bare_name({"transform": _header_values})
_NETWORK: Fields = _by_bare_name({"allowlist": _ALLOWLIST})
_ENVIRONMENT: Fields = _by_bare_name({"network": _NETWORK})
_RESPONSE: Fields = _by_bare_name(
    {
        # The request's tools, repeated.
        "tools": _TOOL,
        # OpenAI's items, those of a stored prompt included.
        "output": _ITEM,
        "instructions": _ITEM,
        # An interaction's, and the environment it ran in.
        "input": _ITEM,
        "steps": _ITEM,
        "environment": _ENVIRONMENT,
    }
)
# Where a response, and an item of a conversation, says what failed.
_ERRORS = ("error", "errors")
_RESPONSE_ITEMS = ("output", "instructions", "input", "steps")

# A call's arguments: more than what is stored of them, since an error can
# quote any. ``config`` is google-genai's, ``request`` the other form its
# Interactions API takes.
_REQUEST: Fields = _by_bare_name(
    {
        **_ITEM,
        "input": _ITEM,
        "mcp_servers": _MCP_SERVER,
        "environment": _ENVIRONMENT,
    }
)
_ARGUMENTS: Fields = _by_bare_name(
    {
        **_REQUEST,
        "extra_body": _REQUEST,
        "request": {"body": _REQUEST},
        "config": {"tools": _TOOL, "http_options": {"extra_body": _REQUEST}},
    }
)

# An entry of ``tools`` that can be an MCP server: one that says so, or that has
# no ``type``, which some server can let pass; and, as an error can quote it,
# one whose ``type`` is wrong, which is refused.
_ANY_TOOL: Fields = _by_bare_name({**_TOOL, **_MCP_SERVER})
# Where a text can stand that holds no credential: a prompt, the id of a
# container or an environment, and ``disabled`` for a network.
_CAN_BE_TEXT = (_ITEM, _CONTAINER, _ENVIRONMENT, _NETWORK, _ALLOWLIST)
# The class names of the SDKs' sentinels for an argument left out.
_LEFT_OUT_TYPES = frozenset({"NotGiven", "Omit", "Unset"})

_NAMES = tuple(map(_bare, ("server_label", "name")))


def without_tool_credentials(
    content: dict[str, Any], *arguments: dict[str, Any] | Credentials
) -> dict[str, Any]:
    """A call's ``content`` with the credentials its request gives hosted
    tools replaced by ``<redacted>``, and the URLs they connect to in the
    form that may be stored, also where the text of an error quotes them.
    Everything else is as it was, in the same order. ``arguments`` are the
    call's own, in each state they were in, which can give more than the
    content holds.

    What is found is remembered. A fault on the way raises, and the content is
    not to be sent then: it can quote what was not found. An argument of a shape
    that is not looked into is none (see :class:`NotLookedIntoError`)."""
    stored = dict(content)
    replaced: dict[str, str] = {}
    for part, fields in (("tools", _TOOL), ("input", _ITEM), ("response", _RESPONSE)):
        stored[part] = _replaced(content[part], fields, replaced)
    for state in arguments:
        with contextlib.suppress(NotLookedIntoError):
            if isinstance(state, Credentials):
                replaced |= state.known()
            else:
                # Given beside the content, which is where Anthropic's own
                # servers and an ``extra_body`` are.
                beside = {name: state[name] for name in state if name not in content}
                _collect_given(beside, replaced)
    _remember(replaced)
    failed = [holder for holder in _that_can_fail(stored) if any(map(holder.get, _ERRORS))]
    if failed:
        try:
            given = credentials_given(content, *arguments)
        except Exception:
            given = None
        for holder in failed:
            for key in _ERRORS:
                if key in holder:
                    text = holder[key]
                    # What it could quote is not known: it is not stored.
                    holder[key] = _hidden(text) if given is None else given.taken_out_of_all(text)
    return stored


def _that_can_fail(stored: dict[str, Any]) -> Iterator[dict[Any, Any]]:
    """The response and the items of the conversation, which
    :func:`_replaced` has copied."""
    response = stored["response"]
    places = [stored["input"]]
    if isinstance(response, dict):
        yield response
        places += map(response.get, _RESPONSE_ITEMS)
    for place in places:
        items = place if isinstance(place, list) else [place]
        yield from (item for item in items if isinstance(item, dict))


def _replaced(value: Any, fields: Fields, replaced: dict[str, str], name: str = "") -> Any:
    """``value`` with ``fields`` replaced in it, when it is a dict, or in each
    dict in it, when it is a list, also of lists. A subclass counts, and so does
    a tuple: JSON writes them alike. ``name`` is that of what holds it. What was
    there is added to ``replaced``, as :func:`_collect` adds it."""
    if isinstance(value, dict):
        return _with_fields_replaced(value, fields, replaced, name)
    if isinstance(value, (list, tuple)):
        return [
            _replaced(item, fields, replaced, name)
            if isinstance(item, (dict, list, tuple))
            and not (fields is _ITEM and _begins_with_a_number(item))
            else item
            for item in value
        ]
    return value


def _begins_with_a_number(value: Any) -> bool:
    """Of a list in a call's ``input``: that it is one input of an embeddings
    call, as token ids. There can be hundreds of thousands, and to look at each
    would hold the caller's thread for tens of milliseconds."""
    return isinstance(value, (list, tuple)) and bool(value) and type(value[0]) is int


def _with_fields_replaced(
    value: dict[Any, Any], fields: Fields, replaced: dict[str, str], name: str
) -> dict[Any, Any]:
    copy = dict_copy(value)
    name = _name_in(copy, name)
    lists_tools = fields is _TOOL
    if fields is _TOOL:
        kinds = [kind for kind in _all(copy, "type") if kind is not None]
        if not kinds or any(_bare(kind) in _MCP_SERVER_TYPES for kind in kinds):
            # Another key can say that it is another tool, so its fields stay.
            fields = _ANY_TOOL
    for key, item in copy.items():
        # Definitions can come wrapped, as ``{"tools": [...]}``.
        field = _TOOL if lists_tools and _bare(key) == "tools" else fields.get(_bare(key))
        # A key that is there already: the dict keeps its size.
        if isinstance(field, dict):
            copy[key] = _replaced(item, field, replaced, name)
        elif field is not None:
            copy[key] = field(item, name)
            with contextlib.suppress(NotLookedIntoError):
                _note_all(item, copy[key], replaced)
    return copy


def _all(entry: dict[Any, Any], bare_name: str) -> list[Any]:
    """Every value ``entry`` has under a name that reads as ``bare_name``. There
    can be more than one (``type`` and ``_type``), and none stands for the rest."""
    return [item for key, item in entry.items() if _bare(key) == bare_name]


def _name_in(entry: dict[Any, Any], name: str) -> str:
    """What the entry of an MCP server calls it, else ``name``."""
    names = (each for bare_name in _NAMES for each in _all(entry, bare_name))
    return next((each for each in names if isinstance(each, str)), name)


# ----- the credentials in a text ----------------------------------------------

# The shortest value looked for in a text. A header can say ``1`` or ``true``,
# which would be taken out of the middle of ordinary words; nothing that short
# keeps anybody out.
_SHORTEST_QUOTED = 5
# Values that switch something on or off, and say nothing else: ordinary text too,
# and in JSON the names of its literals.
_FLAGS = frozenset(
    {"true", "false", "null", "none", "yes", "no", "on", "off", "enabled", "disabled"}
)
# Where a text leaves something out, kept by a split.
_ELLIPSIS_RE = re.compile(r"(\.\.\.|\u2026)")


class Credentials:
    """What a call's arguments give hosted tools: each text that could stand
    for a credential in an error, with what is stored in its place. None when
    it is not known: no text can be searched for it then."""

    __slots__ = ("_stored",)

    def __init__(self, stored: dict[str, str] | None) -> None:
        self._stored = stored

    def __bool__(self) -> bool:
        return self._stored is None or bool(self._stored)

    def __repr__(self) -> str:
        count = "unknown" if self._stored is None else len(self._stored)
        return f"<{count} texts not to be stored>"

    def __reduce__(self) -> tuple[type[Credentials], tuple[dict[str, str]]]:
        # An exception carries one (see base._storable_text), and an
        # application can send an exception to another process.
        return type(self), ({},)

    def known(self) -> dict[str, str]:
        if self._stored is None:
            raise NotLookedIntoError("arguments that were not looked into")
        return self._stored

    def taken_out_of(self, text: str) -> str:
        """``text`` as it may be stored."""
        stored = self.known()
        if not stored:
            return text
        text = self._whole_ones_taken_out_of(text)
        # A text that quotes the arguments shortened can cut a value in two.
        parts = _ELLIPSIS_RE.split(text)
        pieces: dict[str, str] = {}
        for at in range(0, len(parts) - 1, 2):
            before, cut, after = parts[at : at + 3]
            quoted, kept = cut, cut
            if length := max(_beginning_at_the_end_of(before, value) for value in stored):
                parts[at] = before[:-length] + REDACTED
                quoted, kept = before[-length:] + quoted, REDACTED + kept
            if length := max(_end_at_the_beginning_of(after, value) for value in stored):
                parts[at + 2] = REDACTED + after[length:]
                quoted, kept = quoted + after[:length], kept + REDACTED
            if quoted != cut:
                pieces |= dict.fromkeys(_forms(quoted), kept)
        _remember(pieces)
        return "".join(parts)

    def _whole_ones_taken_out_of(self, text: str) -> str:
        stored = self.known()
        # The longest first, so that a URL is found before its password.
        quoted = sorted((value for value in stored if value in text), key=len, reverse=True)
        if not quoted:
            return text
        return re.sub("|".join(map(_where_it_ends, quoted)), lambda m: stored[m[0]], text)

    def taken_out_of_all(self, value: Any) -> Any:
        """``value`` with every text in it as it may be stored."""
        if isinstance(value, str):
            return self.taken_out_of(value)
        if isinstance(value, dict):
            return {
                self.taken_out_of(key) if isinstance(key, str) else key: self.taken_out_of_all(item)
                for key, item in dict_copy(value).items()
            }
        if isinstance(value, (list, tuple)):
            return [self.taken_out_of_all(item) for item in value]
        if isinstance(value, (int, float)):
            # A key of digits alone, which a tool gave back as a number.
            return self.known().get(str(value), value)
        return value


def _where_it_ends(text: str) -> str:
    """The pattern of ``text``. One that ends in a setting whose value is not looked
    for alone, as ``?v=1`` does, is no part of ``?v=10``."""
    _, equals, value = text.rpartition("=")
    short = 0 < len(value) < _SHORTEST_QUOTED or value.lower() in _FLAGS
    return re.escape(text) + (r"(?![\w%]|[.~-]\w)" if equals and short else "")


def _beginning_at_the_end_of(part: str, value: str) -> int:
    """How many characters ``value`` begins with end ``part``; 0 for fewer
    than are looked for."""
    lengths = range(min(len(part), len(value)), _SHORTEST_QUOTED - 1, -1)
    return next((n for n in lengths if part.endswith(value[:n])), 0)


def _end_at_the_beginning_of(part: str, value: str) -> int:
    lengths = range(min(len(part), len(value)), _SHORTEST_QUOTED - 1, -1)
    return next((n for n in lengths if part.startswith(value[-n:])), 0)


class NotLookedIntoError(ValueError):
    """An argument that can hold a credential has a shape that is not looked
    into. Its class name is all that is logged of it."""


def credentials_given(
    *states: dict[str, Any] | Credentials, remembered: bool = True
) -> Credentials:
    """The credentials a call's arguments give hosted tools, in any of the
    ``states`` the arguments were in, one of which can be what was found before.

    Whatever shape the caller gave, either what is in it is found or this
    raises, and a text that could quote it is not stored. So nothing on the
    way to a credential is passed over because it is not known: see
    :func:`_look_into`. What is found is remembered, also when it raises, unless
    ``remembered`` is false: no session captures content yet."""
    stored: dict[str, str] = {}
    try:
        for arguments in states:
            if isinstance(arguments, Credentials):
                stored |= arguments.known()
            else:
                _collect_given(arguments, stored)
    finally:
        if remembered:
            _remember(stored)
    return Credentials(stored)


def _collect_given(arguments: dict[str, Any], stored: dict[str, str]) -> None:
    given = {name: value for name, value in arguments.items() if can_be_quoted(name)}
    _collect(given, _ARGUMENTS, "", stored)


def credentials_to_keep(
    *states: dict[str, Any] | Credentials, remembered: bool = True
) -> Credentials:
    """What :func:`credentials_given` finds now, for a text that comes later,
    when the arguments can be gone or changed; not known for an argument of a
    shape that is not looked into."""
    try:
        return credentials_given(*states, remembered=remembered)
    except NotLookedIntoError:
        return Credentials(None)


# Headers that say how a client speaks HTTP. httpx puts them among a client's
# headers itself; none is a credential, and each value is ordinary text.
_HTTP_HEADERS = frozenset({"accept", "accept-encoding", "connection", "content-type", "user-agent"})


def given_to_connect(
    urls: Iterable[str],
    headers: Iterable[Any] = (),
    values: Iterable[Any] = (),
    *,
    remembered: bool = True,
) -> Credentials:
    """What a connection to an MCP server is given, found, and remembered unless
    ``remembered`` is false, as what a call gives a hosted tool: the server's
    address as each of ``urls``, the values of ``headers`` (each a map or pairs, as
    an HTTP client takes them) and other ``values``. Raises when one cannot be read:
    what the server says can quote it then, and is not to be sent."""
    given = [value for each in headers for value in _values_of(each)]
    servers = [*({"url": url} for url in urls), {"headers": [*given, *values]}]
    return credentials_given({"mcp_servers": servers}, remembered=remembered)


def _values_of(headers: Any) -> Iterator[Any]:
    """The values of ``headers`` but those of :data:`_HTTP_HEADERS`. httpx's own
    can have a name more than once, and joins the values elsewhere."""
    if type(headers) is dict:
        headers = dict_copy(headers)
    pairs = getattr(headers, "multi_items", None) or getattr(headers, "items", None)
    for name, value in headers if pairs is None else pairs():
        name = name.decode() if isinstance(name, bytes) else str(name)
        if name.lower() not in _HTTP_HEADERS:
            yield value


def can_be_quoted(argument: str) -> bool:
    """Whether a call's argument of this name can hold a credential."""
    return _bare(argument) in _ARGUMENTS


def _collect(value: Any, fields: Fields, name: str, stored: dict[str, str]) -> None:
    """Add to ``stored`` what ``fields`` name in ``value``, which :func:`_replaced`
    replaces, and what an error can show of it."""
    inside = _look_into(value)
    if fields is _ITEM and isinstance(inside, list) and set(map(type, inside)) == {int}:
        # Token ids, of which there can be hundreds of thousands. Not before
        # the look: an iterator can fail after it gave some.
        return
    if isinstance(inside, dict):
        name = _name_in(inside, name)
        lists_tools = fields is _TOOL
        if fields is _TOOL:
            fields = _ANY_TOOL
        for key, item in inside.items():
            field = fields.get(_bare(key))
            if lists_tools and _bare(key) == "tools":
                _collect_listed(item, name, stored)
            elif isinstance(field, dict):
                _collect(item, field, name, stored)
            elif field is not None:
                _note_all(item, field(item, name), stored)
    elif isinstance(inside, list):
        for item in inside:
            # Most of a conversation, which can be long, lists no tools.
            if not (fields is _ITEM and type(item) is dict and _lists_none(item)):
                _collect(item, fields, name, stored)
    elif isinstance(inside, str) and not any(fields is each for each in _CAN_BE_TEXT):
        # A text where a tool or its settings belong: a URL alone is one.
        if inside.lstrip()[:1] in ("{", "["):
            raise NotLookedIntoError("JSON given as text")
        _note(inside, _address(inside, name) if "://" in inside else REDACTED, stored)


def _lists_none(item: dict[Any, Any]) -> bool:
    return not any(_bare(key) in _ITEM for key in dict_copy(item))


def _collect_listed(value: Any, name: str, stored: dict[str, str]) -> None:
    """:func:`_collect` for the tools an entry of ``tools`` lists itself, where
    a text is a tool's name."""
    inside = _look_into(value)
    for item in inside if isinstance(inside, list) else [inside]:
        if not isinstance(item, str) or item.lstrip()[:1] in ("{", "["):
            _collect(item, _TOOL, name, stored)


def _look_into(value: Any) -> dict[Any, Any] | list[Any] | str | None:
    """What ``value`` holds: a dict for a mapping or an SDK's model, a list for
    any other collection, a text for a text, bytes or a number, None for what
    holds nothing to look for. Raises for everything else: an iterator, which
    is the SDK's to read, one that failed while the sensor read it, and an
    object of a type that is not known, which could show what it holds."""
    if value is None or isinstance(value, bool) or type(value).__name__ in _LEFT_OUT_TYPES:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return value.decode()
    if isinstance(value, numbers.Number):
        return str(value)
    if type(value) is dict:
        return dict_copy(value)
    if isinstance(value, Mapping):
        # A dict of another type too: it can give its values when they are
        # read, and the SDK sends what it gives, not what it holds.
        return _dict_of(value)
    if isinstance(value, Collection):
        if getattr(value, "error", None) is not None:
            raise NotLookedIntoError("an iterator that failed")
        return list(value)
    if isinstance(value, type) or inspect.isroutine(value):
        # A function given as a tool: its name, and no value of the caller's.
        return None
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dict_copy(dump(exclude_none=True))
    raise NotLookedIntoError(type(value).__name__)


def _dict_of(value: Mapping[Any, Any]) -> dict[Any, Any]:
    """A mapping that is not a plain dict as one. It can have a name more than once,
    as headers do: all its values are under that name then."""
    found: dict[Any, list[Any]] = {}
    for key, item in value.items():
        found.setdefault(key, []).append(item)
    return {key: items[0] if len(items) == 1 else items for key, items in found.items()}


def _texts_in(value: Any) -> Iterator[str]:
    """Every text in the value of a credential's field."""
    inside = _look_into(value)
    if isinstance(inside, str):
        yield value if isinstance(value, str) else inside
    elif inside is not None:
        for item in inside.values() if isinstance(inside, dict) else inside:
            yield from _texts_in(item)


def _note_all(value: Any, kept: Any, stored: dict[str, str]) -> None:
    """Add every text in the ``value`` of a credential's field, which is stored
    as ``kept``."""
    for text in _texts_in(value):
        _note(text, kept if text is value else REDACTED, stored)


def _note(text: str, kept: Any, stored: dict[str, str]) -> None:
    if text == kept:
        return
    if kept != REDACTED and _WEB_ADDRESS_RE.match(text) and _hides_nothing(text):
        # Its shown form can be written another way all the same.
        return
    for quoted, in_its_place in _as_quoted(text, kept):
        if len(quoted) >= _SHORTEST_QUOTED and quoted.lower() not in _FLAGS:
            stored.setdefault(quoted, in_its_place)


def _hides_nothing(url: str) -> bool:
    """Whether the shown form of ``url`` leaves nothing out, or flags alone."""
    user_info, settings = _in_address(url)
    values = (each.partition("=")[2] or each for each in re.split("[&;#?]", settings))
    return not user_info and all(value.lower() in _FLAGS for value in values if value)


def _as_quoted(text: str, kept: str) -> Iterator[tuple[str, str]]:
    """What an error can show of ``text``, stored as ``kept``, each with what
    is stored in its place."""
    for form in _forms(text):
        yield form, kept
    # And what a server read there, a ``+`` as itself or as a space.
    parts = {each for part in _secret_parts(text) for each in (part, unquote(part))}
    for part in parts | {unquote_plus(each) for each in parts}:
        for form in _forms(part):
            yield form, REDACTED


_WEB_ADDRESS_RE = re.compile(r"\s*(?:https?|wss?)://", re.IGNORECASE)
# What no one escapes anywhere: most tokens hold nothing else.
_PLAIN_RE = re.compile(r"[\w.~-]*", re.ASCII)
_ESCAPE_RE = re.compile("%[0-9A-F]{2}")
# What is left as it is, beside letters, digits and ``-._~``, by who escapes a
# value for a URL: Python's ``quote`` with nothing left and as it is called most,
# and httpx, whose errors name the whole URL, for a user-info, a query and a
# fragment.
_LEFT_IN_URLS = (
    "",
    "/",
    "!$%&'()*+,:",
    "!$%&'()*+,/:;=?@[\\]^`{|}",
    "!#$%&'()*+,/:;=?@[\\]^{|}",
)


def _forms(text: str) -> Iterator[str]:
    """``text`` as an error can write it: as it is, and as JSON, Python (the
    SDKs show an answer as a dict) and a URL escape it."""
    yield text
    if _PLAIN_RE.fullmatch(text):
        return
    for form in (text, _in_json(text)):
        yield form
        yield form.replace("\\", "\\\\").replace("'", "\\'")
    escaped = {quote(text, safe=left) for left in _LEFT_IN_URLS} | {quote_plus(text)}
    # A URL can hold another one's part, escaped once more.
    escaped.add(quote(quote(text, safe=""), safe=""))
    yield from escaped
    for form in escaped:
        yield _ESCAPE_RE.sub(lambda escape: escape[0].lower(), form)


def _in_address(url: str) -> tuple[str, str]:
    """The user-info of ``url``, and its query with the fragment."""
    _, _, rest = url.partition("://")
    address = re.split("[?#]", rest, maxsplit=1)[0]
    return address.partition("/")[0].rpartition("@")[0], rest[len(address) + 1 :]


def _secret_parts(text: str) -> Iterator[str]:
    """What is secret in ``text`` alone, without the rest of it. Of a URL its
    user-info, both halves of that (a token is often the user name), the two as
    HTTP sends them, and its query and fragment, whole and by setting. Of
    another text the token after a ``Bearer``, what a ``Basic`` one says, and
    each value where there are several: a cookie, ``Token token="..."``."""
    user_info, settings = _in_address(text)
    user, _, password = user_info.partition(":")
    yield from (user_info, user, password)
    if user_info:
        yield b64encode(f"{unquote(user)}:{unquote(password)}".encode()).decode()
    yield settings
    # Some servers read ``;`` as ``&``; a key can hold one, and a ``?``.
    for setting in {*re.split("[&;#?]", settings), *re.split("[&#]", settings)}:
        value = setting.partition("=")[2]
        # A key can stand there without a name, and end in ``=`` itself.
        yield value if value.strip("=") else setting
    scheme, _, token = text.partition(" ")
    yield token
    if not _WEB_ADDRESS_RE.match(text):
        for setting in re.split("[;,]", text):
            yield setting.partition("=")[2].strip(' "')
        if scheme.lower() == "basic":
            with contextlib.suppress(ValueError):  # it is no such token
                user, _, password = b64decode(token, validate=True).decode().partition(":")
                yield from (user, password)


# ----- the credentials of earlier calls -----------------------------------------

# How many sets of credentials are remembered at least. A call gives one, and so
# does a connection; the same ones count once, and what an event quotes counts as
# given again. An application whose servers are always the same holds a few for as
# long as it runs. This is for one that hands on a token of each of its users: 256
# conversations with different tokens can take turns before one is forgotten. Up to
# twice as many are held, 6 MB when each is of a server with six values that a URL
# escapes, and each event is searched for every one, where it is sent: one token takes
# less than a millisecond in an event of 600 KB, 512 tokens 45 to 140 ms by what the
# text holds, 512 such servers 0.3 to 0.8 s.
_SETS_REMEMBERED = 256


class _Generation:
    """The latest sets of credentials given, by their texts, and those of the
    generation ``before``. ``following`` holds the one that takes
    its place when it is full, put there by whichever thread is first; from any
    generation it leads to the newest."""

    __slots__ = ("before", "following", "given")

    def __init__(self, before: dict[frozenset[str], _Earlier]) -> None:
        self.given: dict[frozenset[str], _Earlier] = {}
        self.before = before
        self.following: dict[str, _Generation] = {}


class _Earlier(Credentials):
    """What a text can quote of an earlier call. Only a whole value is one here,
    and a piece as an error showed it: in a conversation ``https://...`` is
    ordinary text, whatever the URL of a server begins with."""

    __slots__ = ("_looked_for",)

    def __init__(self, stored: dict[str, str]) -> None:
        super().__init__(stored)
        self._looked_for: tuple[bytes, ...] | None = None

    def taken_out_of(self, text: str) -> str:
        return self._whole_ones_taken_out_of(text)

    def quoted_in(self, body: bytes) -> bool:
        """Whether a text in ``body``, which is JSON, holds one."""
        if self._looked_for is None:
            runs = _shortest({_run_in(text) for text in _shortest(self.known())})
            self._looked_for = tuple(run.encode() for run in runs)
        if not any(run in body for run in self._looked_for):
            return False
        return any(_in_json(text).encode() in body for text in _shortest(self.known()))


def _in_json(text: str) -> str:
    return json.dumps(text)[1:-1]


def _shortest(texts: Collection[str]) -> list[str]:
    """``texts`` without those that hold another: a header holds its token."""
    shortest: list[str] = []
    for text in sorted(texts, key=len):
        if not any(each in text for each in shortest):
            shortest.append(text)
    return shortest


def _run_in(text: str) -> str:
    """The longest run of letters and digits in ``text``, which is the same however
    the rest of it is escaped, so that a value is looked for once; ``text`` as JSON
    writes it when that is too short to say much."""
    run = max(re.findall("[A-Za-z0-9]+", text), key=len, default="")
    return run if len(run) >= _SHORTEST_QUOTED else _in_json(text)


_latest = _Generation({})


def _newest() -> _Generation:
    """``_latest``, unless a thread that was held up has put an older one there."""
    latest = _latest
    while latest.following:
        latest = latest.following[""]
    return latest


def _remember(stored: dict[str, str]) -> None:
    """Keep what a call gave, in this process's memory alone, for the events
    that come after it, of any session.

    It runs inside the caller's call, on any thread, and a signal can interrupt
    it and run code that calls the sensor again. So there is no lock to wait
    for: each step that changes something is one call into the interpreter."""
    global _latest
    texts = frozenset(stored)
    # Until it is found there: others can have filled this generation and the
    # next while the thread was held up.
    while texts and texts not in (newest := _newest()).given:
        if len(newest.given) >= _SETS_REMEMBERED:
            newest = _latest = newest.following.setdefault("", _Generation(newest.given))
        newest.given[texts] = _Earlier(dict(stored))


def _earlier_ones_in(body: bytes) -> _Earlier:
    """The credentials of earlier calls that a text in ``body``, which is JSON,
    quotes."""
    newest = _newest()
    found: dict[str, str] = {}
    for given in (newest.before, newest.given):
        for each in list(given.values()):
            if each.quoted_in(body):
                found |= each.known()
                _remember(each.known())
    return _Earlier(found)


def earlier_ones_taken_out_of(text: str) -> str:
    """``text`` without the credentials of earlier calls, before it is cut, which
    can leave a part of one; empty when it cannot be searched."""
    try:
        return _earlier_ones_in(json.dumps(text).encode()).taken_out_of(text)
    except Exception as exc:
        log_fault(_log, "take the credentials of earlier calls out of an error's text", exc)
        return ""


# Beside the captured parts of an event's ``content``: what says which call it
# is, and vectors, which are numbers.
_NOT_SEARCHED = frozenset(
    {"provider", "model", "session_id", "event_id", "captured_at", "embedding_output"}
)
# The texts in an event's ``error``, beside codes and class names.
_ERROR_TEXTS = frozenset({"error_message", "message", "data"})
_ADDRESSES = {"mcp_resource_list": "item_names", "mcp_resource_read": "resource_uri"}
# The fields of an event that hold what was captured, and which keys of each do.
_CAPTURED: dict[str, Callable[[str], bool]] = {
    "content": lambda key: key not in _NOT_SEARCHED,
    "error": lambda key: key in _ERROR_TEXTS,
    "incoming_message": lambda key: key == "body",
    "outgoing_message": lambda key: key == "body",
    "result": lambda key: True,
}


def without_earlier_credentials(event: dict[str, Any], body: bytes) -> dict[str, Any]:
    """``event``, whose JSON is ``body``, with the credentials of earlier calls
    taken out of what was captured; the same object when it quotes none. What
    says whose event it is stays: a header can have an agent's name as value."""
    earlier = _earlier_ones_in(body)
    return _with_captured(event, earlier.taken_out_of_all) if earlier else event


def with_nothing_captured(event: dict[str, Any]) -> dict[str, Any]:
    """``event`` with every captured text replaced."""
    return _with_captured(event, hidden)


def hidden(value: Any) -> Any:
    """What stands for a text, or for each in a list, that could not be searched."""
    return [REDACTED for _ in value] if isinstance(value, list) else _hidden(value)


def taken_out(given: Credentials, value: Any) -> Any:
    """``value`` with ``given`` taken out of every text in it, each where it stands
    whole. Nothing is remembered, so this is for a session that captures nothing
    too."""
    return _Earlier(given.known()).taken_out_of_all(value)


def field_of_addresses(event: dict[str, Any]) -> str | None:
    """The field of ``event`` that holds the addresses of an MCP server's resources:
    the server can put the key it was connected with into them. A policy event names
    the resource where it names a tool otherwise."""
    if event.get("originating_call_context") == "read_resource":
        return "tool_name"
    return _ADDRESSES.get(event.get("event_type", ""))


def _with_captured(event: dict[str, Any], change: Callable[[Any], Any]) -> dict[str, Any]:
    changed = dict_copy(event)
    for name, is_captured in _CAPTURED.items():
        value = changed.get(name)
        if isinstance(value, dict):
            changed[name] = {
                key: change(item) if is_captured(key) else item
                for key, item in dict_copy(value).items()
            }
        elif value is not None:
            changed[name] = change(value)
    addresses = field_of_addresses(event)
    if addresses is not None and changed.get(addresses) is not None:
        changed[addresses] = change(changed[addresses])
    return changed
