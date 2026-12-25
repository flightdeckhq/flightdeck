"""Integration tests for the MCP Protection Policy control-plane API.
Exercises the full chain: handler → store → Postgres
→ migration 000018. Requires `make dev` to be running with API
boot-time auto-create having executed at least once.

Each test creates an isolated flavor (random UUID) so concurrent
runs don't collide on the (scope, scope_value) uniqueness invariant.
A pytest fixture wipes the test policy at end-of-test best-effort.
"""

from __future__ import annotations

import uuid

import pytest
import requests

from .conftest import (
    API_URL,
    auth_headers,
)


def _admin_headers(json_body: bool = True) -> dict[str, str]:
    return auth_headers(json_body=json_body)


def _read_headers(json_body: bool = False) -> dict[str, str]:
    return auth_headers(json_body=json_body)


def _unique_flavor() -> str:
    return f"test-mcp-{uuid.uuid4().hex[:8]}"


def _delete_flavor(flavor: str) -> None:
    requests.delete(
        f"{API_URL}/v1/mcp-policies/{flavor}",
        headers=_admin_headers(json_body=False),
        timeout=5,
    )


# ----- read + resolve -----------------------------------------------


# Reads the one global MCP policy, which the two fall-through tests
# below rewrite while they run.
@pytest.mark.exclusive
def test_global_policy_auto_created_at_boot() -> None:
    """API boot ensures the empty blocklist global policy exists."""
    r = requests.get(
        f"{API_URL}/v1/mcp-policies/global", headers=_read_headers(), timeout=5
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scope"] == "global"
    assert body["mode"] in ("allowlist", "blocklist")


def test_get_missing_flavor_returns_404() -> None:
    flavor = _unique_flavor()
    r = requests.get(
        f"{API_URL}/v1/mcp-policies/{flavor}", headers=_read_headers(), timeout=5
    )
    assert r.status_code == 404, r.text


# ----- write CRUD round-trip ----------------------------------------


def test_full_crud_round_trip() -> None:
    flavor = _unique_flavor()
    try:
        # POST
        body = {
            "block_on_uncertainty": True,
            "entries": [
                {
                    "server_url": "https://maps.example.com/sse",
                    "server_name": "maps",
                    "entry_kind": "allow",
                    "enforcement": "block",
                }
            ],
        }
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        assert r.status_code == 201, r.text
        created = r.json()
        assert len(created["entries"]) == 1

        # GET
        r = requests.get(
            f"{API_URL}/v1/mcp-policies/{flavor}", headers=_read_headers(), timeout=5
        )
        assert r.status_code == 200, r.text
        assert r.json()["block_on_uncertainty"] is True

        # PUT — replace entries
        body2 = {
            "block_on_uncertainty": False,
            "entries": [
                {
                    "server_url": "https://search.example.com",
                    "server_name": "search",
                    "entry_kind": "deny",
                    "enforcement": "warn",
                }
            ],
        }
        r = requests.put(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body2,
            timeout=5,
        )
        assert r.status_code == 200, r.text
        updated = r.json()
        assert updated["block_on_uncertainty"] is False

        # DELETE
        r = requests.delete(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(json_body=False),
            timeout=5,
        )
        assert r.status_code == 204, r.text

        # GET after delete
        r = requests.get(
            f"{API_URL}/v1/mcp-policies/{flavor}", headers=_read_headers(), timeout=5
        )
        assert r.status_code == 404
    finally:
        _delete_flavor(flavor)


def test_post_duplicate_flavor_returns_409() -> None:
    flavor = _unique_flavor()
    body = {"block_on_uncertainty": False, "entries": []}
    try:
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        assert r.status_code == 201
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        assert r.status_code == 409
    finally:
        _delete_flavor(flavor)


def test_post_with_mode_on_flavor_rejected() -> None:
    flavor = _unique_flavor()
    body = {
        "mode": "allowlist",  # invalid here: mode is global-only
        "block_on_uncertainty": False,
        "entries": [],
    }
    try:
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        assert r.status_code == 400
        assert "mode is global-only" in r.text
    finally:
        _delete_flavor(flavor)


# ----- versions + audit log ----------------------------------------


def test_audit_log_records_each_mutation() -> None:
    flavor = _unique_flavor()
    try:
        body = {"block_on_uncertainty": False, "entries": []}
        requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        body["block_on_uncertainty"] = True
        requests.put(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        r = requests.get(
            f"{API_URL}/v1/mcp-policies/{flavor}/audit-log",
            headers=_admin_headers(json_body=False),
            timeout=5,
        )
        assert r.status_code == 200, r.text
        logs = r.json()
        types = {log["event_type"] for log in logs}
        assert "policy_created" in types
        assert "policy_updated" in types
    finally:
        _delete_flavor(flavor)


# ----- server addresses ---------------------------------------------


def _entry(server_url: str, server_name: str) -> dict[str, str]:
    return {"server_url": server_url, "server_name": server_name, "entry_kind": "deny"}


def _resolve(flavor: str, server_url: str) -> dict[str, str]:
    r = requests.get(
        f"{API_URL}/v1/mcp-policies/resolve",
        params={"flavor": flavor, "server_url": server_url, "server_name": "srv"},
        headers=_read_headers(),
        timeout=5,
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_entry_addresses_are_stored_read_back_and_resolved() -> None:
    """A reference stays as typed, an encoded path keeps its encoding, and
    each entry resolves for another spelling of its address."""
    flavor = _unique_flavor()
    cases = [
        # (typed, stored, another spelling)
        (
            "https://${MCP_HOST:-mcp.example.com}/mcp?key=1",
            "https://${MCP_HOST:-mcp.example.com}/mcp",
            "https://${MCP_HOST}/mcp",
        ),
        # The spelling is the entry's own shown form.
        (
            "${API_BASE_URL:-https://api.example.com}/mcp?key=1",
            "${API_BASE_URL:-https://api.example.com}/mcp",
            "${API_BASE_URL}/mcp",
        ),
        (
            "https://h.example.com/a/%%32e%%32e/mcp",
            "https://h.example.com/a/%252e%252e/mcp",
            "https://h.example.com/a/%%32e%%32e/mcp",
        ),
        (
            "https://Enc.example.com:443/a%20b/%6dcp",
            "https://enc.example.com/a%20b/mcp",
            "https://enc.example.com/x/../a b/mcp",
        ),
        (
            "npx  srv --home $HOME",
            "stdio://npx srv --home $HOME",
            "npx srv --home $HOME",
        ),
        (
            "named://Claude.AI/My Docs",
            "named://claude.ai/My Docs",
            "named://claude.ai/My Docs",
        ),
    ]
    try:
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json={
                "entries": [
                    _entry(typed, f"s{i}") for i, (typed, _, _) in enumerate(cases)
                ]
            },
            timeout=5,
        )
        assert r.status_code == 201, r.text
        r = requests.get(
            f"{API_URL}/v1/mcp-policies/{flavor}", headers=_read_headers(), timeout=5
        )
        stored = {e["server_name"]: e["server_url"] for e in r.json()["entries"]}
        assert stored == {f"s{i}": want for i, (_, want, _) in enumerate(cases)}
        for _, _, spelling in cases:
            result = _resolve(flavor, spelling)
            assert (result["decision_path"], result["decision"]) == (
                "flavor_entry",
                "block",
            ), spelling
    finally:
        _delete_flavor(flavor)


def test_an_unreadable_url_is_refused_in_an_entry_and_denied_on_resolve() -> None:
    """Node reads this URL as evil.example, httpx as allowed.example: no
    entry can be saved for it, and a deny entry for any URL applies to it."""
    flavor = _unique_flavor()
    unreadable = "https://evil.example\\@allowed.example/mcp"
    try:
        entries = [
            _entry("https://denied.example/mcp", "denied"),
            _entry(unreadable, "odd"),
        ]
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json={"entries": entries},
            timeout=5,
        )
        assert r.status_code == 400, r.text
        assert r.json()["error"].startswith(
            "entry[1]: server_url cannot be read for certain"
        )

        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json={"entries": entries[:1]},
            timeout=5,
        )
        assert r.status_code == 201, r.text
        result = _resolve(flavor, unreadable)
        assert (result["decision_path"], result["decision"]) == (
            "flavor_entry",
            "block",
        )
    finally:
        _delete_flavor(flavor)


# ----- resolve precedence -------------------------------------------


def test_resolve_returns_decision_path() -> None:
    flavor = _unique_flavor()
    try:
        body = {
            "block_on_uncertainty": False,
            "entries": [
                {
                    "server_url": "https://resolved.example.com",
                    "server_name": "resolved",
                    "entry_kind": "deny",
                    "enforcement": "block",
                }
            ],
        }
        requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        r = requests.get(
            f"{API_URL}/v1/mcp-policies/resolve",
            params={
                "flavor": flavor,
                "server_url": "https://resolved.example.com",
                "server_name": "resolved",
            },
            headers=_read_headers(),
            timeout=5,
        )
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["decision"] == "block"
        assert result["decision_path"] == "flavor_entry"
    finally:
        _delete_flavor(flavor)


# Resolve cascade contract.
#
# The dashboard's MCPServerPolicyPill drives a `decision_path`-aware
# render: flavor_entry / global_entry returns explicit chroma; only
# mode_default falls through to the subdued "(default)" treatment.
# These tests lock the cascade so a future refactor of the resolver
# can't silently regress the precedence.


# Rewrites the global MCP policy for its duration, and every resolve
# on the stack reads it.
@pytest.mark.exclusive
def test_resolve_falls_through_flavor_to_global_entry() -> None:
    """When the flavor's policy has NO matching entry but the global
    policy does, resolve must return decision_path=global_entry with
    the global entry's enforcement decision. A buggy
    resolver could short-circuit on flavor with a missing-match → no
    fall-through; this test would catch that regression."""
    # The global policy is auto-created at API boot and is
    # initially empty. We mutate it for this test, then restore it
    # at teardown so other tests aren't affected.
    flavor = _unique_flavor()
    server_url = f"https://global-only-{uuid.uuid4().hex[:6]}.example.com"
    server_name = f"global-only-{uuid.uuid4().hex[:6]}"

    # Snapshot current global so we can restore in `finally`.
    global_get = requests.get(
        f"{API_URL}/v1/mcp-policies/global", headers=_read_headers(), timeout=5
    )
    assert global_get.status_code == 200
    saved_global = global_get.json()

    try:
        # Flavor policy exists but has NO entry for this server.
        flavor_body = {
            "block_on_uncertainty": False,
            "entries": [],
        }
        requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=flavor_body,
            timeout=5,
        )
        # Global policy gets the matching entry.
        global_body = {
            "mode": saved_global.get("mode", "blocklist"),
            "block_on_uncertainty": False,
            "entries": [
                {
                    "server_url": server_url,
                    "server_name": server_name,
                    "entry_kind": "deny",
                    "enforcement": "block",
                }
            ],
        }
        requests.put(
            f"{API_URL}/v1/mcp-policies/global",
            headers=_admin_headers(),
            json=global_body,
            timeout=5,
        )

        r = requests.get(
            f"{API_URL}/v1/mcp-policies/resolve",
            params={
                "flavor": flavor,
                "server_url": server_url,
                "server_name": server_name,
            },
            headers=_read_headers(),
            timeout=5,
        )
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["decision_path"] == "global_entry", (
            f"expected fall-through to global_entry; got {result!r}"
        )
        assert result["decision"] == "block"
        assert result["scope"] == "global"
    finally:
        _delete_flavor(flavor)
        # Restore global to its pre-test state (empty entries by
        # default — boot auto-create starts empty).
        restore_body = {
            "mode": saved_global.get("mode", "blocklist"),
            "block_on_uncertainty": saved_global.get("block_on_uncertainty", False),
            "entries": saved_global.get("entries") or [],
        }
        requests.put(
            f"{API_URL}/v1/mcp-policies/global",
            headers=_admin_headers(),
            json=restore_body,
            timeout=5,
        )


# Needs the global MCP policy to hold no entry for its server while
# it runs.
@pytest.mark.exclusive
def test_resolve_falls_through_to_mode_default() -> None:
    """When neither the flavor nor the global has a matching entry,
    resolve falls through to the global's mode default. Result
    semantics:
    - allowlist mode → block (nothing on the allow-list explicitly
      permits this server, so it's blocked).
    - blocklist mode → allow (nothing on the block-list explicitly
      denies this server, so it's allowed).

    Locks the "no explicit policy entry — using mode default"
    semantic the dashboard pill renders as "(default)"."""
    flavor = _unique_flavor()
    server_url = f"https://orphan-{uuid.uuid4().hex[:6]}.example.com"
    server_name = f"orphan-{uuid.uuid4().hex[:6]}"

    global_get = requests.get(
        f"{API_URL}/v1/mcp-policies/global", headers=_read_headers(), timeout=5
    )
    saved_global = global_get.json()

    try:
        # Flavor policy with no entries; global is unchanged (empty
        # entries from boot or restored from a previous test).
        requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json={"block_on_uncertainty": False, "entries": []},
            timeout=5,
        )

        r = requests.get(
            f"{API_URL}/v1/mcp-policies/resolve",
            params={
                "flavor": flavor,
                "server_url": server_url,
                "server_name": server_name,
            },
            headers=_read_headers(),
            timeout=5,
        )
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["decision_path"] == "mode_default", (
            f"expected mode_default fallthrough; got {result!r}"
        )
        # The actual decision depends on the global mode at boot
        # time (default: blocklist → allow). Lock both arms via
        # explicit assertion against the global's mode.
        if saved_global.get("mode") == "allowlist":
            assert result["decision"] == "block"
        else:
            assert result["decision"] == "allow"
    finally:
        _delete_flavor(flavor)


# ----- power features ---------------------------------------------


def test_metrics_returns_empty_for_policy_without_events() -> None:
    flavor = _unique_flavor()
    try:
        body = {"block_on_uncertainty": False, "entries": []}
        requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        r = requests.get(
            f"{API_URL}/v1/mcp-policies/{flavor}/metrics?period=24h",
            headers=_admin_headers(json_body=False),
            timeout=5,
        )
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["period"] == "24h"
        # The response carries granularity + a
        # zero-filled bucket array alongside the legacy
        # *_per_server aggregates. Empty events ⇒ empty
        # aggregates; the bucket array is zero-filled to the
        # 24-hour window at hour granularity, so each entry has
        # empty Blocks/Warns slices but the slot itself exists.
        assert result["granularity"] == "hour"
        assert isinstance(result["buckets"], list)
        assert len(result["buckets"]) > 0
        for bucket in result["buckets"]:
            assert "timestamp" in bucket
            assert bucket["blocks"] == []
            assert bucket["warns"] == []
        assert result["blocks_per_server"] == []
        assert result["warns_per_server"] == []
    finally:
        _delete_flavor(flavor)


def test_templates_list_includes_three() -> None:
    r = requests.get(
        f"{API_URL}/v1/mcp-policies/templates", headers=_read_headers(), timeout=5
    )
    assert r.status_code == 200, r.text
    templates = r.json()
    names = {t["name"] for t in templates}
    assert names == {"strict-baseline", "permissive-dev", "strict-with-common-allows"}


def test_apply_template_writes_audit_log_entry() -> None:
    flavor = _unique_flavor()
    try:
        body = {"block_on_uncertainty": False, "entries": []}
        requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}",
            headers=_admin_headers(),
            json=body,
            timeout=5,
        )
        r = requests.post(
            f"{API_URL}/v1/mcp-policies/{flavor}/apply_template",
            headers=_admin_headers(),
            json={"template": "strict-baseline"},
            timeout=5,
        )
        assert r.status_code == 200, r.text
        r = requests.get(
            f"{API_URL}/v1/mcp-policies/{flavor}/audit-log",
            headers=_admin_headers(json_body=False),
            timeout=5,
        )
        logs = r.json()
        for log in logs:
            payload = log.get("payload", {})
            if payload.get("applied_template") == "strict-baseline":
                return
        raise AssertionError("audit log missing applied_template entry")
    finally:
        _delete_flavor(flavor)
