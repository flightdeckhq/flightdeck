"""Unit tests for ``flightdeck_sensor.interceptor.mcp_identity``.

``contracts/mcp_identity_vectors.json`` holds the identity algorithm's
cases. The Claude Code plugin (``plugin/tests/mcp_identity.test.mjs``) and
the Go package (``api/mcpidentity``) pass the same ones, so an
implementation that drifts fails its own suite.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flightdeck_sensor.interceptor.mcp_identity import (
    canonicalize_url,
    fingerprint,
    fingerprint_short,
    match_form,
    shown_form,
)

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


def test_canonicalize_url_reads_an_entry_in_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FLIGHTDECK_TEST_HOST", "h.example")
    assert canonicalize_url("HTTPS://${FLIGHTDECK_TEST_HOST}:443/x") == "https://h.example/x"
    assert canonicalize_url("npx  srv $FLIGHTDECK_TEST_HOST") == "stdio://npx srv h.example"


def test_canonicalize_url_of_an_unreadable_url_does_not_raise() -> None:
    assert canonicalize_url("https://example.com:99999/mcp") == "named://unreadable/unnamed"


def test_shown_form_of_an_unreadable_url_carries_the_server_name() -> None:
    text = "https://u:p@ex\u00e4mple.com/mcp"
    assert shown_form(text, "url", " Maps \t two ") == "named://unreadable/Maps two"
    assert shown_form(text, "url", "") == "named://unreadable/unnamed"


# ----- Standalone edge cases ----------------------------------------


def test_canonicalize_empty_string_is_stdio_empty() -> None:
    """An empty input is treated as stdio with an empty body."""
    assert canonicalize_url("") == "stdio://"


def test_canonicalize_whitespace_only_is_stdio_empty() -> None:
    """Whitespace-only input collapses to an empty stdio body."""
    assert canonicalize_url("   \t  \n ") == "stdio://"


def test_canonicalize_explicit_stdio_prefix() -> None:
    """Input that already carries the ``stdio://`` prefix is
    canonicalised as stdio without double-prefixing."""
    raw = "stdio://npx package"
    assert canonicalize_url(raw) == "stdio://npx package"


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


def test_canonicalize_url_rejects_non_string() -> None:
    """Non-string input is a programming error; raise rather than
    silently converting."""
    with pytest.raises(TypeError):
        canonicalize_url(None)  # type: ignore[arg-type]


def test_fingerprint_rejects_non_string_canonical() -> None:
    with pytest.raises(TypeError):
        fingerprint(None, "name")  # type: ignore[arg-type]


def test_fingerprint_rejects_non_string_name() -> None:
    with pytest.raises(TypeError):
        fingerprint("https://example.com", None)  # type: ignore[arg-type]


def test_canonicalize_http_default_port_explicit_match() -> None:
    """Direct test of HTTP default-port stripping (mirrors fixture
    ``http-default-port-stripped`` but with http:// instead of
    https:// to lock both default ports)."""
    assert canonicalize_url("http://example.com:80/api") == "http://example.com/api"


def test_canonicalize_stdio_env_var_dollar_form() -> None:
    """The ``$VAR`` shape (no braces) resolves the same way as
    ``${VAR}``."""
    import os

    os.environ["FLIGHTDECK_TEST_DOLLAR_FORM"] = "/x"
    try:
        assert canonicalize_url("cmd $FLIGHTDECK_TEST_DOLLAR_FORM/data") == "stdio://cmd /x/data"
    finally:
        del os.environ["FLIGHTDECK_TEST_DOLLAR_FORM"]
