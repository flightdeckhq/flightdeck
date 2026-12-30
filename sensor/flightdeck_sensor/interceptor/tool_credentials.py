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

import json
import re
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
# of the dict it holds, or of each dict in the list it holds. The names are in
# snake case and stand for camel case too: Gemini's API takes both, and
# google-genai 3.9 mixes them in one request.
Fields: TypeAlias = "dict[str, Fields | Callable[[Any, str], Any]]"

_MCP_SERVER: Fields = {
    "authorization": _hidden,
    "authorization_token": _hidden,
    "headers": _header_values,
    "server_url": _address,
    "url": _address,
}
# The ``type`` of a ``tools`` entry that names an MCP server: OpenAI's, the
# Gemini Interactions API's, and that of Anthropic's ``mcp_servers``, which
# litellm takes among its ``tools``.
_MCP_SERVER_TYPES = ("mcp", "mcp_server", "url")

# OpenAI's container, for its code interpreter and its shell.
_CONTAINER: Fields = {"network_policy": {"domain_secrets": {"value": _hidden}}}
_SEARCH: Fields = {"api_key": _hidden}
_API_KEY: Fields = {"api_key_string": _hidden}
_GOOGLE_AUTH: Fields = {
    "api_key": _hidden,
    "api_key_config": _API_KEY,
    "oauth_config": {"access_token": _hidden},
    "oidc_config": {"id_token": _hidden},
}
# An entry of ``tools`` that is no MCP server.
_TOOL: Fields = {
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
# An item of a conversation: OpenAI's ``additional_tools`` and
# ``tool_search_output`` and Gemini's ``system_input`` list tools.
_ITEM: Fields = {"tools": _TOOL, "added_tools": _TOOL, "removed_tools": _TOOL}
_ENVIRONMENT: Fields = {"network": {"allowlist": {"transform": _header_values}}}
_RESPONSE: Fields = {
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
# Where a response, and an item of a conversation, says what failed.
_ERRORS = ("error", "errors")
_RESPONSE_ITEMS = ("output", "instructions", "input", "steps")

# A call's arguments: more than what is stored of them, since an error can
# quote any. ``config`` is google-genai's, ``request`` the other form its
# Interactions API takes.
_REQUEST: Fields = {
    **_ITEM,
    "input": _ITEM,
    "mcp_servers": _MCP_SERVER,
    "environment": _ENVIRONMENT,
}
_ARGUMENTS: Fields = {
    **_REQUEST,
    "extra_body": _REQUEST,
    "request": {"body": _REQUEST},
    "config": {"tools": _TOOL, "http_options": {"extra_body": _REQUEST}},
}

_NAMES = ("server_label", "name")
_CAPITAL_RE = re.compile("[A-Z]")


def without_tool_credentials(
    content: dict[str, Any], arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    """A call's ``content`` with the credentials its request gives hosted
    tools replaced by ``<redacted>``, and the URLs they connect to in the
    form that may be stored, also where the text of an error quotes them.
    Everything else is as it was, in the same order. ``arguments`` are the
    call's own, which can give more than the content holds."""
    stored = dict(content)
    for part, fields in (("tools", _TOOL), ("input", _ITEM), ("response", _RESPONSE)):
        stored[part] = _replaced(content[part], fields)
    failed = [holder for holder in _that_can_fail(stored) if any(map(holder.get, _ERRORS))]
    if failed:
        given = credentials_given({**content, **(arguments or {})})
        for holder in failed:
            for key in _ERRORS:
                if key in holder:
                    holder[key] = given.taken_out_of_all(holder[key])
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
    dict in it, when it is a list. A subclass counts, and so does a tuple:
    JSON writes them alike. ``name`` is that of what holds it."""
    if isinstance(value, dict):
        return _with_fields_replaced(value, fields, name)
    if isinstance(value, (list, tuple)):
        return [
            _with_fields_replaced(item, fields, name) if isinstance(item, dict) else item
            for item in value
        ]
    return value


def _with_fields_replaced(value: dict[Any, Any], fields: Fields, name: str) -> dict[Any, Any]:
    copy = dict_copy(value)
    name = next((n for n in map(copy.get, _NAMES) if isinstance(n, str)), name)
    if fields is _TOOL and copy.get("type") in _MCP_SERVER_TYPES:
        fields = _MCP_SERVER
    for key, item in copy.items():
        field = fields.get(_snake_case(key)) if isinstance(key, str) else None
        if field is not None:
            # A key that is there already: the dict keeps its size.
            copy[key] = (
                _replaced(item, field, name) if isinstance(field, dict) else field(item, name)
            )
    return copy


def _snake_case(key: str) -> str:
    return _CAPITAL_RE.sub(lambda capital: "_" + capital[0].lower(), key)


# ----- the credentials in a text ----------------------------------------------

# The shortest value looked for in a text. A header can say ``1`` or ``true``,
# which would be taken out of the middle of ordinary words; nothing that short
# keeps anybody out.
_SHORTEST_QUOTED = 5
# Where a text leaves something out, kept by a split.
_ELLIPSIS_RE = re.compile(r"(\.\.\.|\u2026)")


class Credentials:
    """What a call's arguments give hosted tools: each text that could stand
    for a credential in an error, with what is stored in its place."""

    __slots__ = ("_stored",)

    def __init__(self, stored: dict[str, str]) -> None:
        self._stored = stored

    def __bool__(self) -> bool:
        return bool(self._stored)

    def __repr__(self) -> str:
        return f"<{len(self._stored)} texts not to be stored>"

    def __reduce__(self) -> tuple[type[Credentials], tuple[dict[str, str]]]:
        # An exception carries one (see base._storable_text), and an
        # application can send an exception to another process.
        return type(self), ({},)

    def taken_out_of(self, text: str) -> str:
        """``text`` as it may be stored."""
        if not self._stored:
            return text
        # The longest first, so that a URL is found before its password.
        quoted = sorted(self._stored, key=len, reverse=True)
        text = re.sub("|".join(map(re.escape, quoted)), lambda m: self._stored[m[0]], text)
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


def credentials_given(arguments: dict[str, Any]) -> Credentials:
    """The credentials a call's ``arguments`` give hosted tools."""
    given = {
        name: _plain(value)
        for name, value in dict_copy(arguments).items()
        if isinstance(name, str) and name in _ARGUMENTS
    }
    stored: dict[str, str] = {}
    _note_replaced(given, _replaced(given, _ARGUMENTS), stored)
    return Credentials(stored)


def _plain(value: Any) -> Any:
    """``value`` with the SDKs' models in it as dicts. An iterator is not
    read: it is the SDK's to read."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in dict_copy(value).items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    dump = None if isinstance(value, type) else getattr(value, "model_dump", None)
    return _plain(dump(exclude_none=True)) if callable(dump) else value


def _note_replaced(given: Any, kept: Any, stored: dict[str, str]) -> None:
    """Add to ``stored`` each text of ``given`` that ``kept``, the same with
    its credentials replaced, does not hold."""
    if given is kept:
        return
    if isinstance(given, dict) and isinstance(kept, dict):
        for key, item in kept.items():
            _note_replaced(given[key], item, stored)
    elif isinstance(given, list) and isinstance(kept, list):
        for item, other in zip(given, kept, strict=True):
            _note_replaced(item, other, stored)
    elif isinstance(kept, str) and given != kept:
        for text in _texts_in(given):
            for quoted, in_its_place in _as_quoted(text, kept):
                if len(quoted) >= _SHORTEST_QUOTED:
                    stored.setdefault(quoted, in_its_place)


def _texts_in(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _texts_in(item)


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
