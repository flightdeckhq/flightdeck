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

Where they stand is written down below as the shape of the JSON that leads
to them. A field counts only there, whatever it is called elsewhere: a
function's parameters can have any name.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, TypeAlias

from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor.mcp_identity import shown_form

if TYPE_CHECKING:
    from collections.abc import Callable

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


def _address(value: Any, name: str) -> Any:
    """The URL a tool connects to, for the MCP server called ``name``, as it
    may be stored: it can hold a password, or a key in its query."""
    return shown_form(value, "url", name) if isinstance(value, str) else _hidden(value)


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
_RESPONSE: Fields = {
    # The request's tools, repeated.
    "tools": _TOOL,
    # OpenAI's items, those of a stored prompt included.
    "output": _ITEM,
    "instructions": _ITEM,
    # An interaction's, and the environment it ran in.
    "input": _ITEM,
    "steps": _ITEM,
    "environment": {"network": {"allowlist": {"transform": _header_values}}},
}

_NAMES = ("server_label", "name")
_CAPITAL_RE = re.compile("[A-Z]")


def without_tool_credentials(content: dict[str, Any]) -> dict[str, Any]:
    """A call's ``content`` with the credentials its request gives hosted
    tools replaced by ``<redacted>``, and the URLs they connect to in the
    form that may be stored. Everything else is as it was, in the same
    order."""
    stored = dict(content)
    for part, fields in (("tools", _TOOL), ("input", _ITEM), ("response", _RESPONSE)):
        stored[part] = _replaced(content[part], fields)
    return stored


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
