"""Keeps the credentials of hosted MCP servers out of captured content.

A request can name an MCP server that the provider connects to by itself,
and hand the provider the credentials for it: a token, header values, or a
password or key in the server's URL. Content capture stores a request as
the provider received it, except for these (ARCHITECTURE.md, Content
Capture > Credentials of a hosted MCP server).

:func:`without_mcp_credentials` is the one place that takes them out. It
works on the content of a call, as it is about to be put on an event, and
changes nothing it is given: the arguments are the caller's and the
response can be the object the caller gets.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.core.tool_capture import REDACTED
from flightdeck_sensor.interceptor.mcp_identity import shown_form

if TYPE_CHECKING:
    from collections.abc import Callable

# The ``type`` of a ``tools`` entry that names an MCP server: OpenAI's, the
# Gemini Interactions API's, and that of Anthropic's ``mcp_servers``, which
# litellm takes among its ``tools``.
_SERVER_TYPES = ("mcp", "mcp_server", "url")
# Where a tool of a Gemini ``generateContent`` request holds its MCP servers,
# and where each of them holds its URL and headers. The API takes both
# spellings, and google-genai 3.9 sends one of each.
_SERVER_LISTS = ("mcpServers", "mcp_servers")
_TRANSPORTS = ("streamableHttpTransport", "streamable_http_transport")

# The fields of an entry, whichever provider's it is.
_TOKENS = ("authorization", "authorization_token")
_HEADERS = "headers"
_URLS = ("server_url", "url")
_NAMES = ("server_label", "name")

# Where a conversation lists tools beside the request's own ``tools``: under
# these names of an item (OpenAI's ``additional_tools`` and
# ``tool_search_output``, Gemini's ``system_input``) and of a response, which
# repeats the request's.
_TOOL_LISTS = ("tools", "added_tools", "removed_tools")
# Where a response holds such items: OpenAI's output, and its instructions
# when they came from a stored prompt; an interaction's steps.
_RESPONSE_ITEMS = ("output", "instructions", "steps")


def without_mcp_credentials(content: dict[str, Any]) -> dict[str, Any]:
    """A call's ``content`` with the credentials of every MCP server it
    names replaced by ``<redacted>`` and the server's URL in the form that
    may be stored. Everything else is as it was, in the same order."""
    stored = dict(content)
    stored["tools"] = _each(content["tools"], _tool)
    stored["input"] = _each(content["input"], _item)
    response = content["response"]
    if isinstance(response, dict):
        response = _item(response)
        _replace(response, _RESPONSE_ITEMS, _item)
        stored["response"] = response
    return stored


def _each(value: Any, change: Callable[[dict[Any, Any]], dict[Any, Any]]) -> Any:
    """``value`` with ``change`` applied to it, when it is a dict, or to each
    dict in it, when it is a list. A subclass counts, and so does a tuple:
    JSON writes them alike."""
    if isinstance(value, dict):
        return change(value)
    if isinstance(value, (list, tuple)):
        return [change(item) if isinstance(item, dict) else item for item in value]
    return value


def _replace(
    copy: dict[Any, Any],
    fields: tuple[str, ...],
    change: Callable[[dict[Any, Any]], dict[Any, Any]],
) -> None:
    """Apply ``change`` to what ``copy`` holds under each of ``fields``."""
    for field in fields:
        if field in copy:
            copy[field] = _each(copy[field], change)


def _item(item: dict[Any, Any]) -> dict[Any, Any]:
    """An item of a conversation, or a response, that may list tools."""
    copy = dict_copy(item)
    _replace(copy, _TOOL_LISTS, _tool)
    return copy


def _tool(tool: dict[Any, Any]) -> dict[Any, Any]:
    """An entry of ``tools``. Only its type, or the place a server stands
    in, says that it names an MCP server: a function's parameters can have
    any name, ``headers`` and ``url`` included."""
    if tool.get("type") in _SERVER_TYPES:
        return _server(tool, _name(tool))
    copy = dict_copy(tool)
    _replace(copy, _SERVER_LISTS, _gemini_server)
    return copy


def _gemini_server(server: dict[Any, Any]) -> dict[Any, Any]:
    """An entry of ``mcpServers``, whose URL and headers are its
    transport's."""
    copy = dict_copy(server)
    name = _name(server)
    _replace(copy, _TRANSPORTS, lambda transport: _server(transport, name))
    return copy


def _name(entry: dict[Any, Any]) -> str:
    return next((name for name in map(entry.get, _NAMES) if isinstance(name, str)), "")


def _server(entry: dict[Any, Any], name: str) -> dict[Any, Any]:
    """The fields that say how to reach the server called ``name``."""
    copy = dict_copy(entry)
    for field in _TOKENS:
        if field in copy:
            copy[field] = _hidden(copy[field])
    headers = copy.get(_HEADERS)
    if isinstance(headers, dict):
        # Every value: a server can take its key in any header.
        copy[_HEADERS] = {key: _hidden(value) for key, value in dict_copy(headers).items()}
    elif _HEADERS in copy:
        copy[_HEADERS] = _hidden(headers)
    for field in _URLS:
        if field in copy:
            url = copy[field]
            copy[field] = shown_form(url, "url", name) if isinstance(url, str) else _hidden(url)
    return copy


def _hidden(value: Any) -> str | None:
    """What stands for a credential. Null is none, and says so."""
    return None if value is None else REDACTED
