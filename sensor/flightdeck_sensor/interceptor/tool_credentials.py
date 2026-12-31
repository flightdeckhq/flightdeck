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

Where they stand is written down below as the shape of the JSON that leads
to them. A field counts only there, whatever it is called elsewhere: a
function's parameters can have any name.
"""

from __future__ import annotations

import inspect
import json
import numbers
import re
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any, TypeAlias
from urllib.parse import quote, unquote

from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor.mcp_identity import shown_form

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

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
    content holds."""
    stored = dict(content)
    for part, fields in (("tools", _TOOL), ("input", _ITEM), ("response", _RESPONSE)):
        stored[part] = _replaced(content[part], fields)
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


def _replaced(value: Any, fields: Fields, name: str = "") -> Any:
    """``value`` with ``fields`` replaced in it, when it is a dict, or in each
    dict in it, when it is a list, also of lists. A subclass counts, and so does
    a tuple: JSON writes them alike. ``name`` is that of what holds it."""
    if isinstance(value, dict):
        return _with_fields_replaced(value, fields, name)
    if isinstance(value, (list, tuple)):
        return [
            _replaced(item, fields, name)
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


def _with_fields_replaced(value: dict[Any, Any], fields: Fields, name: str) -> dict[Any, Any]:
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
        if field is not None:
            # A key that is there already: the dict keeps its size.
            copy[key] = (
                _replaced(item, field, name) if isinstance(field, dict) else field(item, name)
            )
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
        # The longest first, so that a URL is found before its password.
        quoted = sorted(stored, key=len, reverse=True)
        text = re.sub("|".join(map(re.escape, quoted)), lambda m: stored[m[0]], text)
        # A text that quotes the arguments shortened can cut a value in two.
        parts = _ELLIPSIS_RE.split(text)
        for at in range(0, len(parts) - 1, 2):
            before, after = parts[at], parts[at + 2]
            if length := max(_beginning_at_the_end_of(before, value) for value in quoted):
                parts[at] = before[:-length] + REDACTED
            if length := max(_end_at_the_beginning_of(after, value) for value in quoted):
                parts[at + 2] = REDACTED + after[length:]
        return "".join(parts)

    def taken_out_of_all(self, value: Any) -> Any:
        """``value`` with every text in it as it may be stored."""
        if isinstance(value, str):
            return self.taken_out_of(value)
        if isinstance(value, dict):
            return {key: self.taken_out_of_all(item) for key, item in dict_copy(value).items()}
        if isinstance(value, (list, tuple)):
            return [self.taken_out_of_all(item) for item in value]
        return value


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


def credentials_given(*states: dict[str, Any] | Credentials) -> Credentials:
    """The credentials a call's arguments give hosted tools, in any of the
    ``states`` the arguments were in, one of which can be what was found before.

    Whatever shape the caller gave, either what is in it is found or this
    raises, and a text that could quote it is not stored. So nothing on the
    way to a credential is passed over because it is not known: see
    :func:`_look_into`."""
    stored: dict[str, str] = {}
    for arguments in states:
        if isinstance(arguments, Credentials):
            stored |= arguments.known()
            continue
        given = {name: value for name, value in arguments.items() if can_be_quoted(name)}
        _collect(given, _ARGUMENTS, "", stored)
    return Credentials(stored)


def credentials_to_keep(*states: dict[str, Any] | Credentials) -> Credentials:
    """What :func:`credentials_given` finds now, for a text that comes later,
    when the arguments can be gone or changed; not known where it raises."""
    try:
        return credentials_given(*states)
    except Exception:
        return Credentials(None)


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
                kept = field(item, name)
                for text in _texts_in(item):
                    _note(text, kept if text is item else REDACTED, stored)
    elif isinstance(inside, list):
        for item in inside:
            _collect(item, fields, name, stored)
    elif isinstance(inside, str) and not any(fields is each for each in _CAN_BE_TEXT):
        # A text where a tool or its settings belong: a URL alone is one.
        if inside.lstrip()[:1] in ("{", "["):
            raise NotLookedIntoError("JSON given as text")
        _note(inside, REDACTED, stored)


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


def _note(text: str, kept: Any, stored: dict[str, str]) -> None:
    if text == kept:
        return
    for quoted, in_its_place in _as_quoted(text, kept):
        if len(quoted) >= _SHORTEST_QUOTED:
            stored.setdefault(quoted, in_its_place)


def _as_quoted(text: str, kept: str) -> Iterator[tuple[str, str]]:
    """What an error can show of ``text``, stored as ``kept``, each with what
    is stored in its place."""
    for form in _forms(text):
        yield form, kept
    for part in _secret_parts(text):
        for form in (*_forms(part), *_forms(unquote(part))):
            yield form, REDACTED


def _forms(text: str) -> Iterator[str]:
    """``text`` as an error can write it: as it is, and as JSON, Python (the
    SDKs show an answer as a dict) and a URL escape it."""
    for form in (text, json.dumps(text)[1:-1]):
        yield form
        yield form.replace("\\", "\\\\").replace("'", "\\'")
    yield quote(text, safe="")
    yield quote(text)


def _secret_parts(text: str) -> Iterator[str]:
    """What is secret in ``text`` alone, without the rest of it: the token
    after a ``Bearer``; of a URL its user-info, both halves of that (a token
    is often the user name), and its query and fragment, whole and by setting."""
    yield text.partition(" ")[2]
    _, _, rest = text.partition("://")
    address = re.split("[?#]", rest, maxsplit=1)[0]
    user_info = address.partition("/")[0].rpartition("@")[0]
    user, _, password = user_info.partition(":")
    yield from (user_info, user, password)
    settings = rest[len(address) + 1 :]
    yield settings
    for setting in re.split("[&;#?]", settings):
        value = setting.partition("=")[2]
        # A key can stand there without a name, and end in ``=`` itself.
        yield value if value.strip("=") else setting
