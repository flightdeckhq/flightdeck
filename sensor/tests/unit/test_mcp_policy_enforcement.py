"""Unit tests for MCP Protection Policy enforcement.

Covers the enforcement matrix:

  - Policy decision evaluation (cache miss, flavor entry, global
    entry, mode default, block-on-uncertainty failsafe).
  - Soft-launch downgrade (warn / enforce / invalid env override).
  - Event emission shape for warn / block / name-drift.
  - MCPPolicyBlocked exception fields and message.
  - Integration with the call_tool wrapper helper functions.
  - Concurrency safety on the cache.
  - Wrapper failure paths (policy lookup raises, payload build raises,
    queue flush raises) — all swallowed without crashing the user
    call.

Mocks the HTTP transport so the cache populate path is exercised
end-to-end without a live control plane.
"""

from __future__ import annotations

import json
import threading
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from flightdeck_sensor.core.exceptions import MCPPolicyBlocked
from flightdeck_sensor.core.mcp_policy import (
    MCPPolicyCache,
    MCPPolicyDecision,
)
from flightdeck_sensor.core.types import EventType
from flightdeck_sensor.interceptor.mcp import (
    _build_policy_event_extras,
    _enforce_call_tool_policy,
    _extract_server_url,
)
from flightdeck_sensor.interceptor.mcp_identity import (
    fingerprint_short,
    shown_form,
)

# ----- Fixtures + helpers -----------------------------------------


def _global_doc(
    *, mode: str = "blocklist", entries: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "id": "global-id",
        "scope": "global",
        "scope_value": None,
        "mode": mode,
        "block_on_uncertainty": False,
        "entries": entries or [],
    }


def _flavor_doc(
    *,
    scope_value: str = "production",
    block_on_uncertainty: bool = False,
    entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"flavor-{scope_value}-id",
        "scope": "flavor",
        "scope_value": scope_value,
        "mode": None,
        "block_on_uncertainty": block_on_uncertainty,
        "entries": entries or [],
    }


def _entry(
    *,
    server_url: str,
    server_name: str,
    entry_kind: str = "allow",
    enforcement: str | None = None,
) -> dict[str, Any]:
    canonical = shown_form(server_url, "entry", server_name)
    return {
        "id": f"entry-{server_name}",
        "policy_id": "stub",
        "server_url": canonical,
        "server_name": server_name,
        "fingerprint": fingerprint_short(canonical, server_name),
        "entry_kind": entry_kind,
        "enforcement": enforcement,
    }


class _FakeHTTPResponse:
    def __init__(self, body: dict[str, Any]) -> None:
        self._body = json.dumps(body).encode()

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_a: Any) -> None:
        pass

    def read(self) -> bytes:
        return self._body


def _populate_cache(
    cache: MCPPolicyCache,
    *,
    global_doc: dict[str, Any] | None = None,
    flavor_doc: dict[str, Any] | None = None,
    flavor_name: str | None = "production",
) -> None:
    """Populate the cache via the public populate path with mocked
    HTTP. Mirrors what the sensor's _preflight_mcp_policy does."""

    def _fake_urlopen(req: Any, timeout: int = 0) -> Any:  # noqa: ARG001
        url = getattr(req, "full_url", "")
        if "/v1/mcp-policies/global" in url:
            if global_doc is None:
                raise RuntimeError("no global doc configured")
            return _FakeHTTPResponse(global_doc)
        return _FakeHTTPResponse(flavor_doc) if flavor_doc else _FakeHTTPResponse({})

    with patch("flightdeck_sensor.core.mcp_policy.urllib.request.urlopen", _fake_urlopen):
        cache.populate_from_control_plane(
            api_url="http://localhost:4000/api",
            token="tok_dev",
            flavor=flavor_name,
        )


# ----- MCPPolicyCache.evaluate -----------------------------------


def test_evaluate_flavor_allow_entry_returns_allow() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode="allowlist"),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://x.example.com",
                    server_name="x",
                )
            ]
        ),
    )
    decision = cache.evaluate("https://x.example.com", "x")
    assert decision.decision == "allow"
    assert decision.decision_path == "flavor_entry"


def test_evaluate_flavor_deny_entry_returns_block_by_default() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://x.example.com",
                    server_name="x",
                    entry_kind="deny",
                )
            ]
        ),
    )
    decision = cache.evaluate("https://x.example.com", "x")
    assert decision.decision == "block"
    assert decision.decision_path == "flavor_entry"


def test_evaluate_flavor_deny_with_warn_enforcement() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://x.example.com",
                    server_name="x",
                    entry_kind="deny",
                    enforcement="warn",
                )
            ]
        ),
    )
    decision = cache.evaluate("https://x.example.com", "x")
    assert decision.decision == "warn"


def test_evaluate_global_entry_used_when_flavor_empty() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(
            mode="blocklist",
            entries=[
                _entry(
                    server_url="https://g.example.com",
                    server_name="g",
                    entry_kind="deny",
                    enforcement="block",
                )
            ],
        ),
        flavor_doc=_flavor_doc(),
    )
    decision = cache.evaluate("https://g.example.com", "g")
    assert decision.decision_path == "global_entry"
    assert decision.decision == "block"


def test_evaluate_flavor_overrides_global_for_same_url() -> None:
    cache = MCPPolicyCache()
    same_url = "https://shared.example.com"
    same_name = "shared"
    _populate_cache(
        cache,
        global_doc=_global_doc(
            entries=[
                _entry(
                    server_url=same_url,
                    server_name=same_name,
                    entry_kind="deny",
                    enforcement="block",
                )
            ]
        ),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url=same_url,
                    server_name=same_name,
                    entry_kind="allow",
                )
            ]
        ),
    )
    decision = cache.evaluate(same_url, same_name)
    assert decision.decision == "allow"
    assert decision.decision_path == "flavor_entry"


def test_evaluate_mode_default_allowlist_blocks_unmatched() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode="allowlist"),
        flavor_doc=_flavor_doc(),
    )
    decision = cache.evaluate("https://unknown.example.com", "unknown")
    assert decision.decision_path == "mode_default"
    assert decision.decision == "block"


def test_evaluate_mode_default_blocklist_allows_unmatched() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode="blocklist"),
        flavor_doc=_flavor_doc(),
    )
    decision = cache.evaluate("https://unknown.example.com", "unknown")
    assert decision.decision_path == "mode_default"
    assert decision.decision == "allow"


def test_evaluate_block_on_uncertainty_attributes_to_flavor() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode="allowlist"),
        flavor_doc=_flavor_doc(scope_value="production", block_on_uncertainty=True),
    )
    decision = cache.evaluate("https://unknown.example.com", "unknown")
    assert decision.decision == "block"
    assert decision.scope == "flavor:production"
    assert decision.block_on_uncertainty is True


def test_evaluate_empty_cache_with_failsafe_blocks() -> None:
    cache = MCPPolicyCache(mcp_block_on_uncertainty=True)
    decision = cache.evaluate("https://unknown.example.com", "unknown")
    assert decision.decision == "block"
    assert decision.scope == "local_failsafe"
    assert decision.decision_path == "mode_default"
    assert decision.policy_id == "local"


def test_evaluate_empty_cache_without_failsafe_fails_open() -> None:
    cache = MCPPolicyCache(mcp_block_on_uncertainty=False)
    decision = cache.evaluate("https://unknown.example.com", "unknown")
    assert decision.decision == "allow"
    assert decision.scope == "fail_open"


def test_evaluate_canonical_url_normalisation_drives_lookup() -> None:
    # The cache stored a canonical URL; the agent passes a non-
    # canonical variant that canonicalizes to the same value.
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode="allowlist"),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://Maps.Example.COM:443/SSE",
                    server_name="maps",
                )
            ]
        ),
    )
    decision = cache.evaluate("HTTPS://maps.example.com:443/SSE", "maps")
    assert decision.decision == "allow"


# ----- populate path ----------------------------------------------


def test_evaluate_matches_the_url_whatever_name_the_server_reports() -> None:
    """Identity is the server URL: an entry recorded under one name still
    applies when the server reports another name, or none (an mcp 2.x
    server may omit its server_info), so a deny cannot be stepped around
    by renaming the server."""
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode="blocklist"),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://maps.example.com/mcp",
                    server_name="maps",
                    entry_kind="deny",
                    enforcement="block",
                )
            ]
        ),
    )
    for reported_name in ("maps", "maps-v2", ""):
        decision = cache.evaluate("https://maps.example.com/mcp", reported_name)
        assert decision.decision == "block", reported_name
        assert decision.decision_path == "flavor_entry"


_URL = "https://x.example.com/mcp"
_DENY_WARN = _entry(server_url=_URL, server_name="w", entry_kind="deny", enforcement="warn")
_DENY = _entry(server_url=_URL, server_name="b", entry_kind="deny", enforcement="block")
_ALLOW = _entry(server_url=_URL, server_name="a")
_DENY_COMMAND = _entry(server_url="npx srv", server_name="c", entry_kind="deny")
_DENY_NAME = _entry(server_url="named://claude.ai/x", server_name="n", entry_kind="deny")


@pytest.mark.parametrize(
    ("mode", "flavor", "global_", "decision", "path"),
    [
        ("blocklist", [], [], "allow", "mode_default"),
        ("allowlist", [], [], "block", "mode_default"),
        ("blocklist", [], [_DENY_WARN], "warn", "global_entry"),
        ("blocklist", [_DENY_WARN], [_DENY], "block", "global_entry"),
        ("blocklist", [_DENY], [_DENY], "block", "flavor_entry"),
        ("allowlist", [_DENY_WARN], [], "block", "mode_default"),
        ("allowlist", [], [_DENY], "block", "global_entry"),
        ("blocklist", [_ALLOW], [_DENY_WARN], "warn", "global_entry"),
        ("allowlist", [_ALLOW], [_ALLOW], "block", "mode_default"),
        ("blocklist", [_ALLOW], [_ALLOW], "allow", "mode_default"),
        # What denies a command or a name says nothing about a URL.
        ("blocklist", [_DENY_COMMAND], [_DENY_NAME], "allow", "mode_default"),
    ],
)
def test_an_unreadable_url_gets_the_strictest_decision_the_policy_holds(
    mode: str,
    flavor: list[dict[str, Any]],
    global_: list[dict[str, Any]],
    decision: str,
    path: str,
) -> None:
    """The plugin's suite (mcp_policy.test.mjs) has the same rows."""
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode=mode, entries=global_),
        flavor_doc=_flavor_doc(entries=flavor),
    )
    made = cache.evaluate("https:/x.example.com/mcp", "x", "url")
    assert (made.decision, made.decision_path, made.unreadable) == (decision, path, True)


_CONTRACT = Path(__file__).resolve().parents[3] / "contracts" / "mcp_identity_vectors.json"
_VECTORS = json.loads(_CONTRACT.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _VECTORS["matching"], ids=lambda case: case["id"])
@pytest.mark.parametrize("given", [True, False], ids=["given env", "process env"])
def test_an_entry_decides_about_the_servers_the_shared_cases_name(
    monkeypatch: pytest.MonkeyPatch, case: dict[str, Any], given: bool
) -> None:
    """The plugin's suite (mcp_policy.test.mjs) and the API's have the same
    cases. An environment is given for a program that expands an address
    itself; a command is otherwise read in the process's own."""
    env = case.get("env", _VECTORS["env"])
    if not given:
        if case["kind"] == "url" and "$" in case["text"]:
            pytest.skip("this process expands no reference in a URL")
        for name in {**_VECTORS["env"], **env}:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
    applying = []
    for kind, mode in (("allow", "allowlist"), ("deny", "blocklist")):
        cache = MCPPolicyCache()
        entry = {"id": "e", "fingerprint": "f", "server_url": case["entry"], "entry_kind": kind}
        _populate_cache(cache, global_doc=_global_doc(mode=mode, entries=[entry]))
        made = cache.evaluate(case["text"], "srv", case["kind"], env if given else None)
        if made.decision_path == "global_entry":
            assert made.decision == {"allow": "allow", "deny": "block"}[kind]
            applying.append(kind)
    assert applying == case["applies"]


def _entries(scope: str, entries: list[list[str]]) -> list[dict[str, Any]]:
    """Entries of the shared cases, each named by its address."""
    return [
        {
            "id": f"{scope} {address}",
            "fingerprint": f"{scope} {n}",
            "server_url": address,
            "server_name": address,
            "entry_kind": "allow" if says == "allow" else "deny",
            "enforcement": None if says == "allow" else says,
        }
        for n, (address, says) in enumerate(entries)
    ]


@pytest.mark.parametrize("case", _VECTORS["decisions"], ids=lambda case: case["id"])
def test_a_command_with_a_credential_meets_the_entries_of_both_its_forms(
    case: dict[str, Any],
) -> None:
    """The plugin's suite (mcp_policy.test.mjs) and the API's have the same
    cases."""
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode=case["mode"], entries=_entries("global", case["global"])),
        flavor_doc=_flavor_doc(entries=_entries("flavor", case["flavor"])),
    )
    made = cache.evaluate(tuple(case["text"].split()), "srv", "command")
    assert made == cache.evaluate(case["text"], "srv", "command"), "the command as one text"
    assert (made.decision, made.decision_path) == (case["decision"], case["path"])
    decides = case["decides"]
    assert made.matched_entry_label == decides
    scope = case["path"].removesuffix("_entry")
    assert made.matched_entry_id == (None if decides is None else f"{scope} {decides}")
    assert made.fingerprint == fingerprint_short(shown_form(case["text"], "command", "srv"), "srv")


def test_an_entry_in_either_form_gives_a_command_the_name_it_knows() -> None:
    for address in ("npx srv --token one", "stdio://npx srv --token <redacted>"):
        cache = MCPPolicyCache()
        _populate_cache(cache, global_doc=_global_doc(entries=[{**_DENY, "server_url": address}]))
        command = ("npx", "srv", "--token", "one")
        assert cache.lookup_known_name(command, "command") == "b", address
        assert cache.lookup_known_name(("npx", "srv"), "command") is None


def test_an_entry_for_a_reported_name_counts_beside_both_forms_of_a_command() -> None:
    allowed = {**_DENY, "entry_kind": "allow", "enforcement": None}
    by_name = {**_DENY, "id": "n", "fingerprint": "n", "server_url": "named://unidentified/srv"}
    cache = MCPPolicyCache()
    entry = {**allowed, "server_url": "npx srv --token <redacted>"}
    _populate_cache(cache, global_doc=_global_doc(mode="allowlist", entries=[entry, by_name]))
    command = ("npx", "srv", "--token", "one")
    assert cache.evaluate(command, "srv", "command").decision == "allow"
    made = cache.evaluate(command, "srv", "command", reported=True)
    assert (made.decision, made.matched_entry_id) == ("block", "n")


def test_an_older_entry_names_the_server_that_reports_another_name() -> None:
    cache = MCPPolicyCache()
    entry = {**_DENY, "server_url": "https://::1:8080/mcp"}
    _populate_cache(cache, global_doc=_global_doc(entries=[entry]))
    assert cache.lookup_known_name("https://[::1]:8080/mcp", "url") == "b"
    assert cache.lookup_known_name("https://[::2]:8080/mcp", "url") is None


def test_a_url_shown_as_another_server_counts_as_unreadable() -> None:
    """Its fingerprint is not the other server's."""
    cache = MCPPolicyCache()
    _populate_cache(cache, global_doc=_global_doc(mode="allowlist", entries=[]))
    url = "https://evil.example${SHELL}@allowed.example/mcp"
    made = cache.evaluate(url, "docs", "url", {"SHELL": "/bin/zsh"})
    assert (made.decision, made.unreadable) == ("block", True)
    assert made.fingerprint == fingerprint_short("named://unreadable/docs", "docs")


def test_an_entry_with_a_reference_matches_where_the_variable_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    denied = {**_DENY, "server_url": "https://${MCP_HOST}/mcp"}
    for host, decision in (("x.example.com", "block"), ("y.example.com", "allow"), (None, "allow")):
        if host is None:
            monkeypatch.delenv("MCP_HOST")
        else:
            monkeypatch.setenv("MCP_HOST", host)
        cache = MCPPolicyCache()
        _populate_cache(cache, global_doc=_global_doc(entries=[denied]))
        assert cache.evaluate(_URL, "x", "url").decision == decision, host


def test_a_policy_with_a_reference_does_not_show_its_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """The value is in memory only: not in what a log line would print."""
    monkeypatch.setenv("API_KEY", "planted-SECRET")
    cache = MCPPolicyCache()
    entry = {**_DENY, "server_url": "npx srv ${API_KEY}"}
    _populate_cache(cache, global_doc=_global_doc(entries=[entry]))
    assert cache.known_servers() == [("npx srv ${API_KEY}", "b")]
    made = cache.evaluate("npx srv planted-SECRET", "x", "command")
    assert made.decision == "block"
    assert "planted-SECRET" not in repr((cache._global_entries, made))


def test_evaluate_picks_the_strictest_entry_for_a_url() -> None:
    """Entries for one URL under different names: the strictest wins,
    whatever their order."""
    for order in (("allow", "warn", "block"), ("block", "warn", "allow")):
        kinds = {
            "allow": {"entry_kind": "allow"},
            "warn": {"entry_kind": "deny", "enforcement": "warn"},
            "block": {"entry_kind": "deny", "enforcement": "block"},
        }
        cache = MCPPolicyCache()
        _populate_cache(
            cache,
            global_doc=_global_doc(mode="blocklist"),
            flavor_doc=_flavor_doc(
                entries=[
                    _entry(server_url="https://x.example.com/mcp", server_name=f"n-{k}", **kinds[k])
                    for k in order
                ]
            ),
        )
        assert cache.evaluate("https://x.example.com/mcp", "anything").decision == "block", order


def test_populate_handles_missing_flavor_404() -> None:
    """When the flavor policy doesn't exist (HTTP 404), only the
    global policy populates and evaluation falls through to global."""
    import urllib.error

    def _fake_urlopen(req: Any, timeout: int = 0) -> Any:  # noqa: ARG001
        if "/v1/mcp-policies/global" in req.full_url:
            return _FakeHTTPResponse(_global_doc(mode="blocklist"))
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    cache = MCPPolicyCache()
    with patch("flightdeck_sensor.core.mcp_policy.urllib.request.urlopen", _fake_urlopen):
        cache.populate_from_control_plane(
            api_url="http://localhost",
            token="t",
            flavor="missing",
        )
    assert cache.is_populated()
    decision = cache.evaluate("https://x.example.com", "x")
    assert decision.decision == "allow"  # blocklist mode default


def test_populate_failure_leaves_cache_empty() -> None:
    def _raise(_: Any, timeout: int = 0) -> Any:
        raise OSError("network down")

    cache = MCPPolicyCache(mcp_block_on_uncertainty=True)
    with patch("flightdeck_sensor.core.mcp_policy.urllib.request.urlopen", _raise):
        cache.populate_from_control_plane(
            api_url="http://localhost",
            token="t",
            flavor="x",
        )
    assert cache.is_populated() is False
    # Failsafe blocks unmatched URLs
    decision = cache.evaluate("https://unknown.example.com", "unknown")
    assert decision.decision == "block"


# ----- a fetch while a policy is loaded ------------------------------


_MAPS = "https://maps.example.com"
_WIKI = "https://wiki.example.com"
_OTHER = "https://other.example.com"


class _Body(_FakeHTTPResponse):
    """An answer of 200 with this body, whatever it is."""

    def __init__(self, body: bytes) -> None:
        self._body = body


def _http_error(status: int) -> Exception:
    return urllib.error.HTTPError("http://localhost", status, "x", {}, None)  # type: ignore[arg-type]


FAILED_FETCHES: dict[str, Any] = {
    "refused": urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
    "timed out": TimeoutError("timed out"),
    "a 401": _http_error(401),
    "a 500": _http_error(500),
    "a 503": _http_error(503),
    "a page": _Body(b"<html>back in a minute</html>"),
    "nothing": _Body(b""),
    "a list": _Body(b"[]"),
    "an object that is no policy": _Body(b"{}"),
    "entries that are none": _Body(b'{"id": "p", "scope": "global", "entries": ["x"]}'),
}
# A flavor can have no policy; the global one always exists, so a 404 for it
# comes from a wrong address or from a proxy.
NOT_FOUND = _http_error(404)


def _fetch(cache: MCPPolicyCache, global_answer: Any, flavor_answer: Any) -> None:
    """One fetch of both policies, answered with a document or a failure."""

    def answer(req: Any, timeout: int = 0) -> Any:  # noqa: ARG001
        given = global_answer if req.full_url.endswith("/global") else flavor_answer
        if isinstance(given, Exception):
            raise given
        return _FakeHTTPResponse(given) if isinstance(given, dict) else given

    with patch("flightdeck_sensor.core.mcp_policy.urllib.request.urlopen", answer):
        cache.populate_from_control_plane("http://localhost", "t", "production")


def _decisions(cache: MCPPolicyCache) -> list[str]:
    return [cache.evaluate(url, "s").decision for url in (_MAPS, _WIKI, _OTHER)]


def _deny(url: str) -> dict[str, Any]:
    return _entry(server_url=url, server_name="s", entry_kind="deny", enforcement="block")


def _loaded() -> MCPPolicyCache:
    """The global policy blocks one server, the flavor's another."""
    cache = MCPPolicyCache()
    _fetch(cache, _global_doc(entries=[_deny(_MAPS)]), _flavor_doc(entries=[_deny(_WIKI)]))
    assert _decisions(cache) == ["block", "block", "allow"]
    return cache


@pytest.mark.parametrize(
    ("failed", "which"),
    [
        *(
            pytest.param(failed, which, id=f"{name}-{which}")
            for name, failed in FAILED_FETCHES.items()
            for which in ("both", "global", "flavor")
        ),
        pytest.param(NOT_FOUND, "global", id="a 404-global"),
    ],
)
def test_a_fetch_that_fails_leaves_the_loaded_policy_in_force(
    failed: Any, which: str, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty policy would block nothing."""
    cache = _loaded()
    before = cache.snapshot_identity()
    # The scope that is answered gets the policy it had.
    _fetch(
        cache,
        _global_doc(entries=[_deny(_MAPS)]) if which == "flavor" else failed,
        _flavor_doc(entries=[_deny(_WIKI)]) if which == "global" else failed,
    )
    assert _decisions(cache) == ["block", "block", "allow"]
    assert cache.snapshot_identity() == before
    assert cache.is_populated()
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    scopes = {"both": ["global", "production"], "global": ["global"], "flavor": ["production"]}
    assert [line.partition(" (")[0] for line in said] == [
        f"Failed to fetch the {scope} MCP policy; the one that is loaded stays in force"
        for scope in scopes[which]
    ]

    # The next fetch asks again, and what it gets is what applies.
    _fetch(cache, _global_doc(entries=[_deny(_OTHER)]), _http_error(404))
    assert _decisions(cache) == ["allow", "allow", "block"]
    assert "flavor_policy_id" not in cache.snapshot_identity()


@pytest.mark.parametrize("failsafe", [False, True])
@pytest.mark.parametrize(
    "failed", [*FAILED_FETCHES.values(), NOT_FOUND], ids=[*FAILED_FETCHES, "a 404"]
)
def test_a_first_fetch_that_fails_leaves_none_in_force(
    failed: Any, failsafe: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Then ``mcp_block_on_uncertainty`` decides, which is off by default. A
    404 is no failure for the flavor, so it is not said of it."""
    cache = MCPPolicyCache(mcp_block_on_uncertainty=failsafe)
    _fetch(cache, failed, failed)
    assert not cache.is_populated()
    assert _decisions(cache) == ["block" if failsafe else "allow"] * 3
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [line.partition(" (")[0] for line in said] == [
        f"Failed to fetch the {scope} MCP policy; MCP calls are not checked against it"
        for scope in (["global"] if failed is NOT_FOUND else ["global", "production"])
    ]


FETCH_GLOBAL = "Failed to fetch the global MCP policy; "


@pytest.mark.parametrize("failed", [NOT_FOUND, _http_error(500)], ids=["a 404", "a 500"])
def test_a_flavors_404_is_not_believed_where_the_global_policy_was_not_fetched(
    failed: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """At a wrong address, or behind a proxy that knows no such path, the
    flavor's request is answered with a 404 as well."""
    cache = _loaded()
    before = cache.snapshot_identity()
    _fetch(cache, failed, NOT_FOUND)
    assert _decisions(cache) == ["block", "block", "allow"]
    assert cache.snapshot_identity() == before
    (said,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert said.startswith(FETCH_GLOBAL + "the one that is loaded stays in force")


def test_a_flavors_404_beside_the_global_policy_removes_the_flavors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = _loaded()
    _fetch(cache, _global_doc(entries=[_deny(_MAPS)]), NOT_FOUND)
    assert _decisions(cache) == ["block", "allow", "allow"]
    assert cache.snapshot_identity() == {"global_policy_id": "global-id"}
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


@pytest.mark.parametrize("failsafe", [False, True])
def test_a_first_fetch_whose_flavor_answers_404(
    failsafe: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Without the global policy none is in force, and
    ``mcp_block_on_uncertainty`` decides; with it, it applies alone."""
    cache = MCPPolicyCache(mcp_block_on_uncertainty=failsafe)
    _fetch(cache, NOT_FOUND, NOT_FOUND)
    assert not cache.is_populated()
    assert _decisions(cache) == ["block" if failsafe else "allow"] * 3
    (said,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert said.startswith(FETCH_GLOBAL + "MCP calls are not checked against it")
    caplog.clear()

    cache = MCPPolicyCache(mcp_block_on_uncertainty=failsafe)
    _fetch(cache, _global_doc(entries=[_deny(_MAPS)]), NOT_FOUND)
    assert cache.is_populated()
    assert _decisions(cache) == ["block", "allow", "allow"]
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


# ----- known_servers + lookup_known_name ---------------------------


def test_lookup_known_name_returns_policy_name() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://maps.example.com",
                    server_name="maps-canonical",
                )
            ]
        ),
    )
    assert cache.lookup_known_name("https://maps.example.com") == "maps-canonical"


def test_lookup_known_name_returns_none_when_url_unknown() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(),
        flavor_doc=_flavor_doc(),
    )
    assert cache.lookup_known_name("https://unknown.example.com") is None


def test_known_servers_lists_both_scopes() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(
            entries=[
                _entry(
                    server_url="https://g.example.com",
                    server_name="g",
                )
            ]
        ),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://f.example.com",
                    server_name="f",
                )
            ]
        ),
    )
    servers = cache.known_servers()
    names = {name for _, name in servers}
    assert names == {"g", "f"}


# ----- _enforce_call_tool_policy hook ------------------------------


def _make_fake_session(*, decision: MCPPolicyDecision) -> Any:
    fake = MagicMock()
    fake.mcp_policy = MagicMock()
    fake.mcp_policy.evaluate = MagicMock(return_value=decision)
    fake._build_payload = MagicMock(return_value={"event_type": "test", "extras": {}})
    fake.event_queue = MagicMock()
    return fake


def test_enforce_allow_returns_none() -> None:
    fake = _make_fake_session(
        decision=MCPPolicyDecision(
            decision="allow",
            decision_path="flavor_entry",
            policy_id="p",
            scope="flavor:x",
            fingerprint="abc",
        )
    )
    blocked = _enforce_call_tool_policy(
        sensor_session=fake,
        server_url="https://x.example.com",
        server_name="x",
        transport="http",
        tool_name="search",
    )
    assert blocked is None
    fake.send.assert_not_called()


def test_enforce_warn_emits_event_returns_none() -> None:
    fake = _make_fake_session(
        decision=MCPPolicyDecision(
            decision="warn",
            decision_path="flavor_entry",
            policy_id="p",
            scope="flavor:x",
            fingerprint="abc",
        )
    )
    blocked = _enforce_call_tool_policy(
        sensor_session=fake,
        server_url="https://x.example.com",
        server_name="x",
        transport="http",
        tool_name="search",
    )
    assert blocked is None
    fake.send.assert_called_once()
    # policy_decision shared block +
    # originating_call_context (defaults to "tool_call") added to the
    # extras. Legacy top-level fields (policy_id, scope, decision_path)
    # stay on the wire until the dashboard reads only the shared
    # policy_decision block.
    fake._build_payload.assert_called_with(
        EventType.POLICY_MCP_WARN,
        server_url="https://x.example.com",
        server_name="x",
        fingerprint="abc",
        tool_name="search",
        policy_id="p",
        scope="flavor:x",
        decision_path="flavor_entry",
        policy_decision={
            "policy_id": "p",
            "scope": "flavor:x",
            "decision": "warn",
            "reason": "Server x warned by flavor entry, enforcement=warn",
            "decision_path": "flavor_entry",
        },
        originating_call_context="tool_call",
        transport="http",
    )


def test_enforce_block_emits_flushes_returns_exception() -> None:
    fake = _make_fake_session(
        decision=MCPPolicyDecision(
            decision="block",
            decision_path="flavor_entry",
            policy_id="p",
            scope="flavor:x",
            fingerprint="abc",
        )
    )
    blocked = _enforce_call_tool_policy(
        sensor_session=fake,
        server_url="https://x.example.com",
        server_name="x",
        transport="http",
        tool_name="search",
    )
    assert isinstance(blocked, MCPPolicyBlocked)
    assert blocked.fingerprint == "abc"
    assert blocked.decision_path == "flavor_entry"
    assert blocked.server_name == "x"
    fake.send.assert_called_once()
    fake.event_queue.flush.assert_called_once()


def test_enforce_evaluate_raises_returns_none() -> None:
    """A policy evaluation bug must NEVER crash the user's MCP call."""
    fake = MagicMock()
    fake.mcp_policy = MagicMock()
    fake.mcp_policy.evaluate = MagicMock(side_effect=RuntimeError("internal bug"))
    fake.event_queue = MagicMock()
    blocked = _enforce_call_tool_policy(
        sensor_session=fake,
        server_url="https://x.example.com",
        server_name="x",
        transport="http",
        tool_name="search",
    )
    assert blocked is None
    fake.send.assert_not_called()


def test_enforce_payload_build_raises_block_still_raised() -> None:
    """Payload-build failure on a block path must NOT swallow the
    block — the agent still must not reach the server."""
    fake = _make_fake_session(
        decision=MCPPolicyDecision(
            decision="block",
            decision_path="flavor_entry",
            policy_id="p",
            scope="flavor:x",
            fingerprint="abc",
        )
    )
    fake._build_payload = MagicMock(side_effect=RuntimeError("payload bug"))
    blocked = _enforce_call_tool_policy(
        sensor_session=fake,
        server_url="https://x.example.com",
        server_name="x",
        transport="http",
        tool_name="search",
    )
    assert isinstance(blocked, MCPPolicyBlocked)


# ----- _build_policy_event_extras ---------------------------------


def test_build_extras_block_includes_block_on_uncertainty() -> None:
    decision = MCPPolicyDecision(
        decision="block",
        decision_path="mode_default",
        policy_id="p",
        scope="flavor:prod",
        fingerprint="abc",
        block_on_uncertainty=True,
    )
    extras = _build_policy_event_extras(
        decision=decision,
        server_url="https://x",
        server_name="x",
        transport="http",
        tool_name="t",
    )
    assert extras["block_on_uncertainty"] is True


def test_build_extras_warn_no_block_on_uncertainty_field() -> None:
    decision = MCPPolicyDecision(
        decision="warn",
        decision_path="flavor_entry",
        policy_id="p",
        scope="flavor:prod",
        fingerprint="abc",
    )
    extras = _build_policy_event_extras(
        decision=decision,
        server_url="https://x",
        server_name="x",
        transport="http",
        tool_name="t",
    )
    assert "block_on_uncertainty" not in extras


# ----- MCPPolicyBlocked exception ---------------------------------


def test_mcp_policy_blocked_carries_attribution() -> None:
    exc = MCPPolicyBlocked(
        server_url="https://x.example.com",
        server_name="x",
        fingerprint="abc",
        policy_id="p1",
        decision_path="flavor_entry",
    )
    assert exc.server_url == "https://x.example.com"
    assert exc.server_name == "x"
    assert exc.fingerprint == "abc"
    assert exc.policy_id == "p1"
    assert exc.decision_path == "flavor_entry"
    assert "x" in str(exc)
    assert "flavor_entry" in str(exc)


def test_mcp_policy_blocked_inherits_from_exception_only() -> None:
    """MCPPolicyBlocked is a
    sibling exception in the BudgetExceededError pattern, NOT a
    subclass of DirectiveError."""
    from flightdeck_sensor.core.exceptions import DirectiveError

    exc = MCPPolicyBlocked(
        server_url="x",
        server_name="x",
        fingerprint="x",
        policy_id="x",
        decision_path="flavor_entry",
    )
    assert isinstance(exc, Exception)
    assert not isinstance(exc, DirectiveError)


# ----- _extract_server_url ----------------------------------------


def test_extract_server_url_http_positional() -> None:
    assert _extract_server_url("http", ("https://x.example.com",), {}) == "https://x.example.com"


def test_extract_server_url_http_kwarg() -> None:
    assert _extract_server_url("http", (), {"url": "https://y"}) == "https://y"


def test_extract_server_url_stdio_with_args() -> None:
    class FakeParams:
        command = "npx"
        args = ["-y", "@scope/server-x", "/data"]

    out = _extract_server_url("stdio", (FakeParams(),), {})
    assert out == ("npx", "-y", "@scope/server-x", "/data")


def test_extract_server_url_unknown_transport_returns_empty() -> None:
    assert _extract_server_url("unknown", ("https://x",), {}) == ""


def test_extract_server_url_missing_returns_empty() -> None:
    assert _extract_server_url("http", (), {}) == ""


# ----- Concurrency ------------------------------------------------


def test_evaluate_thread_safe_under_concurrent_lookup() -> None:
    cache = MCPPolicyCache()
    _populate_cache(
        cache,
        global_doc=_global_doc(mode="allowlist"),
        flavor_doc=_flavor_doc(
            entries=[
                _entry(
                    server_url="https://x.example.com",
                    server_name="x",
                )
            ]
        ),
    )

    results: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def _worker() -> None:
        try:
            for _ in range(50):
                d = cache.evaluate("https://x.example.com", "x")
                with lock:
                    results.append(d.decision)
        except Exception as exc:  # pragma: no cover - test fails loudly
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert all(d == "allow" for d in results)
    assert len(results) == 8 * 50


# ----- EventType enum locks ---------------------------------------


def test_event_type_enum_has_three_new_members() -> None:
    """Wire-shape lock — these strings ride the events.<type> NATS
    subject and the dashboard's filter lookups; they cannot drift."""
    assert EventType.POLICY_MCP_WARN.value == "policy_mcp_warn"
    assert EventType.POLICY_MCP_BLOCK.value == "policy_mcp_block"
    assert EventType.MCP_SERVER_NAME_CHANGED.value == "mcp_server_name_changed"
