"""Unit tests for ``flightdeck_sensor.interceptor.mcp_identity``.

``contracts/mcp_identity_vectors.json`` holds the identity algorithm's
cases. The Claude Code plugin (``plugin/tests/mcp_identity.test.mjs``) and
the Go package (``api/mcpidentity``) pass the same ones, so an
implementation that drifts fails its own suite.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from flightdeck_sensor.interceptor.mcp_identity import (
    entry_may_be_url,
    entry_texts,
    fingerprint,
    fingerprint_short,
    match_form,
    shown_form,
    unidentified,
)

if TYPE_CHECKING:
    from flightdeck_sensor.interceptor.mcp_identity import Kind

_VECTORS_PATH = Path(__file__).resolve().parents[3] / "contracts" / "mcp_identity_vectors.json"
_DOC = json.loads(_VECTORS_PATH.read_text(encoding="utf-8"))
_VECTORS = _DOC["vectors"]
_BY_ID = {"argvalues": _VECTORS, "ids": [v["id"] for v in _VECTORS]}


def _env(vec: dict) -> dict[str, str]:
    return vec.get("env", _DOC["env"])


@pytest.mark.parametrize("vec", **_BY_ID)
def test_match_form(vec: dict) -> None:
    assert match_form(vec["text"], vec["kind"], _env(vec)) == vec["match_form"]


@pytest.mark.parametrize("vec", **_BY_ID)
def test_shown_form(vec: dict) -> None:
    shown = shown_form(vec["text"], vec["kind"], _DOC["server_name"])
    assert shown == vec["shown_form"]
    assert _DOC["secret"] not in shown


@pytest.mark.parametrize("vec", **_BY_ID)
def test_shown_form_where_the_references_are_expanded(vec: dict) -> None:
    shown = shown_form(vec["text"], vec["kind"], _DOC["server_name"], _env(vec))
    assert shown == vec.get("shown_form_with_env", vec["shown_form"])
    assert _DOC["secret"] not in shown


@pytest.mark.parametrize("vec", _DOC["older_entries"], ids=lambda v: v["id"])
def test_entry_texts(vec: dict) -> None:
    assert entry_texts(vec["stored"]) == vec["stands_for"]


@pytest.mark.parametrize("vec", [v for v in _VECTORS if v.get("stored_form") is not None])
def test_the_apis_stored_form_stands_for_the_typed_text(vec: dict) -> None:
    """An entry the API returns matches and is shown as the text typed."""
    stored = vec["stored_form"]
    assert match_form(stored, "entry", _env(vec)) == vec["match_form"]
    assert shown_form(stored, "entry", _DOC["server_name"]) == vec["shown_form"]


@pytest.mark.parametrize("vec", _DOC["fingerprints"], ids=lambda v: v["id"])
def test_fingerprints(vec: dict) -> None:
    assert fingerprint(vec["address"], vec["name"]) == vec["full"]
    assert fingerprint_short(vec["address"], vec["name"]) == vec["short"]


@pytest.mark.parametrize(
    ("text", "kind", "form"),
    [
        ("HTTPS://H.example:443/${X:-y}", "url", "https://h.example/$%7BX:-y%7D"),
        ("https://${X:-h.example}/mcp", "url", None),
        ("npx  srv $X ${X:-y}", "command", "stdio://npx srv $X ${X:-y}"),
    ],
)
def test_match_form_without_an_environment_expands_nothing(
    text: str, kind: Kind, form: str | None
) -> None:
    assert match_form(text, kind, None) == form


@pytest.mark.parametrize(
    ("text", "env", "expected"),
    [
        ("https://h.example/mcp", {}, True),
        ("stdio://wss://h.example/mcp", {}, True),
        # Unreadable, and a URL all the same.
        ("https:/h.example", {}, True),
        ("npx srv ${X}", {}, False),
        ("named://claude.ai/Gmail", {}, False),
        ("${X}/mcp", {"X": "https://h.example"}, True),
        ("${X}/mcp", {"X": "/opt/srv"}, False),
        ("${X:-https://h.example}/mcp", {}, True),
        ("${X:-npx} srv", {}, False),
        # Not set here: it may be a URL where it is.
        ("${X}/mcp", {}, True),
        ("htt${X}/mcp", {}, True),
        ("npx-${X}/mcp", {}, False),
    ],
)
def test_entry_may_be_url(text: str, env: dict[str, str], expected: bool) -> None:
    assert entry_may_be_url(text, env) is expected


def test_unidentified_names_a_server_by_what_it_reports() -> None:
    assert unidentified(" Maps \t two ") == "named://unidentified/Maps two"
    assert unidentified("") == "named://unidentified/unnamed"
    assert match_form(unidentified("Maps"), "entry", {}) == unidentified("Maps")


def test_shown_form_of_an_unreadable_url_carries_the_server_name() -> None:
    text = "https://u:p@ex\u00e4mple.com/mcp"
    assert shown_form(text, "url", " Maps \t two ") == "named://unreadable/Maps two"
    assert shown_form(text, "url", "") == "named://unreadable/unnamed"


# ----- Standalone edge cases ----------------------------------------


@pytest.mark.parametrize("text", ["", "   \t  \n "])
def test_an_entry_without_text_is_an_empty_command(text: str) -> None:
    assert match_form(text, "entry", {}) == "stdio://"


def test_an_explicit_stdio_prefix_is_not_doubled() -> None:
    assert match_form("stdio://npx package", "entry", {}) == "stdio://npx package"


def test_fingerprint_separator_prevents_collision() -> None:
    """The 0x00 separator distinguishes
    (https://a.com, bservice) from (https://a.combservice, '').
    Without the separator both would hash the same string."""
    a = fingerprint("https://a.com", "bservice")
    b = fingerprint("https://a.combservice", "")
    assert a != b


def test_fingerprint_unicode_name() -> None:
    """Non-ASCII names hash deterministically — UTF-8 encoding of
    the concatenated payload is part of the contract."""
    canon = "https://example.com"
    one = fingerprint(canon, "ñame")
    two = fingerprint(canon, "ñame")
    assert one == two
    assert len(one) == 64


def test_fingerprint_short_is_prefix_of_full() -> None:
    """``fingerprint_short`` is the 16-char prefix of
    ``fingerprint`` for any input pair."""
    canon = "https://example.com/api"
    name = "test"
    assert fingerprint_short(canon, name) == fingerprint(canon, name)[:16]


def test_fingerprint_rejects_non_string_canonical() -> None:
    with pytest.raises(TypeError):
        fingerprint(None, "name")  # type: ignore[arg-type]


def test_fingerprint_rejects_non_string_name() -> None:
    with pytest.raises(TypeError):
        fingerprint("https://example.com", None)  # type: ignore[arg-type]


def test_the_default_port_of_http_is_dropped() -> None:
    assert match_form("http://example.com:80/api", "url", {}) == "http://example.com/api"


def test_a_command_expands_a_bare_variable() -> None:
    """``$VAR`` is read as ``${VAR}`` is."""
    assert match_form("cmd $DIR/data", "command", {"DIR": "/x"}) == "stdio://cmd /x/data"
