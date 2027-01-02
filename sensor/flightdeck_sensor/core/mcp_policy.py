"""MCP Protection Policy cache + evaluation.

The sensor fetches the global + flavor MCP policies at session
preflight (alongside the existing token-policy fetch) and caches the
inputs to the resolution algorithm in memory for the session's
lifetime. Per-call ``ClientSession.call_tool`` enforcement consults
this cache, NOT the control plane — Rule 27 forbids latency on the
agent hot path.

Module location is ``core/`` rather than ``interceptor/`` because the
cache + evaluation are policy-state primitives that parallel
``core/policy.py``'s token-budget cache. The MCP interceptor
(``interceptor/mcp.py``) imports this module and calls
:meth:`MCPPolicyCache.evaluate` at the call-tool wrapper site.

Fail-open per Rule 28: any HTTP error during preflight leaves the
cache empty and ``evaluate`` returns ``allow`` for every URL UNLESS
the agent opted into the local failsafe via
``init(mcp_block_on_uncertainty=True)`` — in which case unmatched
URLs in an empty cache return ``block`` with
``decision_path="mode_default"`` and ``scope="local_failsafe"``.

See ARCHITECTURE.md "MCP Protection Policy" for the contract this
module implements.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.interceptor.mcp_identity import (
    entry_may_be_url,
    entry_texts,
    fingerprint_short,
    match_form,
    replaced_form,
    shown_form,
    unidentified,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from flightdeck_sensor.interceptor.mcp_identity import Address, Kind

__all__ = [
    "MCPPolicyCache",
    "MCPPolicyDecision",
]

_log = logging.getLogger("flightdeck_sensor.core.mcp_policy")

# Preflight HTTP timeout. Two calls run sequentially (global +
# flavor); the per-call budget caps the worst-case at 2x this value.
# Matches the 1-second budget the existing token-policy preflight
# uses.
_PREFLIGHT_TIMEOUT_SECS = 1

Decision = Literal["allow", "warn", "block"]
DecisionPath = Literal["flavor_entry", "global_entry", "mode_default"]


@dataclass(frozen=True)
class MCPPolicyDecision:
    """Result of a per-call policy lookup. Mirrors the wire shape of
    ``MCPPolicyResolveResult`` returned by the control plane's
    ``GET /v1/mcp-policies/resolve`` endpoint, so the sensor and the
    plugin can produce byte-identical event payloads from the same
    policy state.

    Carries ``matched_entry_id`` and
    ``matched_entry_label`` to feed the shared ``policy_decision``
    payload block. Both are ``None`` on the mode-default fall-through
    path where no entry matched; populated when the decision came
    from a flavor or global entry hit.
    """

    decision: Decision
    decision_path: DecisionPath
    policy_id: str
    scope: str  # "global" | "flavor:<value>" | "local_failsafe" | "fail_open"
    fingerprint: str
    # Set when the decision came from the mode-default fall-through
    # AND the flavor's block_on_uncertainty toggle was true at lookup
    # time. The emit path uses this to populate the
    # ``block_on_uncertainty`` field on POLICY_MCP_BLOCK payloads.
    block_on_uncertainty: bool = False
    matched_entry_id: str | None = None
    matched_entry_label: str | None = None  # entry's server_name
    # The server's URL cannot be read for certain, so no entry matched it
    # and the strictest decision the policy holds was taken.
    unreadable: bool = False


@dataclass
class _PolicyEntry:
    """In-memory representation of one entry in either the global or
    flavor policy. Fields mirror the API's MCPPolicyEntry shape;
    ``addresses`` is computed when the policy is loaded, so a lookup
    only compares.

    Captures the API's per-entry ``id`` (UUID)
    so MCP-policy emissions can populate ``matched_entry_id`` on the
    shared ``policy_decision`` block.
    """

    entry_id: str  # the entry row's UUID (from the API response)
    fingerprint: str
    server_url: str  # as the API stores it, references unexpanded
    server_name: str
    entry_kind: str  # "allow" | "deny"
    enforcement: str | None  # "warn" | "block" | "interactive" | None
    policy_id: str  # the policy this entry belongs to
    scope: str  # "global" | "flavor:<value>"
    # The match forms in the process's environment (:func:`_entry_addresses`);
    # they can hold the value of a secret variable, or a credential that was
    # typed into a command.
    addresses: frozenset[str] = field(repr=False)

    def addresses_in(self, env: Mapping[str, str] | None) -> frozenset[str]:
        """The match forms in ``env``, the process's own by default."""
        if env is None or "$" not in self.server_url:
            return self.addresses
        return _entry_addresses(self.server_url, env)


@dataclass
class _PolicyHeader:
    """In-memory representation of a policy's mode + flag state.
    Mirrors the API's MCPPolicy non-entries fields."""

    policy_id: str
    scope: str  # "global" | "flavor"
    scope_value: str | None
    mode: str | None  # "allowlist" | "blocklist" — global only
    block_on_uncertainty: bool


# What a scope answered: its policy, or none.
_Fetched: TypeAlias = "tuple[_PolicyHeader | None, dict[str, _PolicyEntry]]"


class MCPPolicyCache:
    """Thread-safe in-memory cache of the global + flavor MCP
    Protection Policies.

    Lifecycle:

    1. Sensor ``init()`` constructs an empty cache.
    2. Session preflight (``Session._preflight_mcp_policy``) calls
       :meth:`populate_from_control_plane` to fetch the global +
       flavor policies. Failures fail-open (empty cache) per Rule 28.
    3. Per-call ``ClientSession.call_tool`` consults
       :meth:`evaluate`. The lookup is O(1) on a dict keyed by
       fingerprint plus a bounded mode-default fall-through.
    4. The policy stays as it was fetched for the session's lifetime:
       nothing calls :meth:`populate_from_control_plane` again. If
       something does, a fetch that fails takes nothing away.

    The ``mcp_block_on_uncertainty`` constructor kwarg is the
    operator failsafe. When the
    control plane is unreachable AND this flag is true, mode-default
    fall-through resolves to block. Default ``False`` preserves the
    fail-open posture.
    """

    def __init__(self, *, mcp_block_on_uncertainty: bool = False) -> None:
        self._lock = threading.Lock()
        self._populated = False
        self._local_failsafe = mcp_block_on_uncertainty
        # Indexed by fingerprint. flavor entries take precedence at
        # lookup time over global entries;
        # populating the dicts separately keeps that contract clear.
        self._flavor_entries: dict[str, _PolicyEntry] = {}
        self._global_entries: dict[str, _PolicyEntry] = {}
        self._global: _PolicyHeader | None = None
        self._flavor: _PolicyHeader | None = None

    # ------------------------------------------------------------------
    # Populate
    # ------------------------------------------------------------------

    def populate_from_control_plane(
        self,
        api_url: str,
        token: str,
        flavor: str | None,
    ) -> None:
        """Fetch the global + flavor policies from the control plane
        and put them in force. Best-effort, each scope for itself: one
        whose fetch fails keeps the policy it has, since an empty one
        would block nothing, and the next call asks for it again. The
        first time that is none.
        """
        with self._lock:
            loaded_global, loaded_flavor = self._global is not None, self._flavor is not None
        new_global = self._fetch_policy(api_url, token, "global", "global", loaded_global)
        new_flavor: _Fetched | None = (None, {})
        if flavor:
            new_flavor = self._fetch_policy(api_url, token, flavor, "flavor", loaded_flavor)
        if new_global is None and new_flavor is not None and new_flavor[0] is None:
            # A wrong address or a proxy answers a 404 to both, so the
            # flavor's says something only beside a global policy.
            new_flavor = None

        # Atomic swap, so that no call is checked against one scope as it
        # is now and the other as it was.
        with self._lock:
            if new_global is not None:
                self._global, self._global_entries = new_global
            if new_flavor is not None:
                self._flavor, self._flavor_entries = new_flavor
            self._populated = (self._global is not None) or (self._flavor is not None)

    def _fetch_policy(
        self,
        api_url: str,
        token: str,
        scope_segment: str,
        scope_kind: str,
        loaded: bool,
    ) -> _Fetched | None:
        """A scope's policy as the control plane answered it; None when it
        did not: it cannot be reached, or answered with an error or with
        something that is no policy. ``loaded`` says that a policy of the
        scope is in force already."""
        url = f"{api_url}/v1/mcp-policies/{scope_segment}"
        failed = f"fetch the {scope_segment} MCP policy; " + (
            "the one that is loaded stays in force"
            if loaded
            else "MCP calls are not checked against it"
        )
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=_PREFLIGHT_TIMEOUT_SECS) as resp:
                parsed = json.loads(resp.read().decode())
                if not isinstance(parsed, dict) or not parsed.get("id"):
                    raise ValueError("the answer is no policy")
                return self._parse_policy(parsed, scope_kind)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and scope_kind == "flavor":
                # Flavor not configured — legitimate empty result. The
                # global policy always exists: a 404 for it comes from a
                # wrong address or a proxy, and says nothing about it.
                return None, {}
            log_fault(_log, failed, exc)
            return None
        except Exception as fault:
            log_fault(_log, failed, fault)
            return None

    def _parse_policy(
        self,
        doc: dict[str, Any],
        scope_kind: str,
    ) -> _Fetched:
        policy_id = str(doc.get("id", ""))
        scope = str(doc.get("scope", scope_kind))
        scope_value = doc.get("scope_value")
        mode = doc.get("mode")
        bou = bool(doc.get("block_on_uncertainty", False))

        header = _PolicyHeader(
            policy_id=policy_id,
            scope=scope,
            scope_value=scope_value if isinstance(scope_value, str) else None,
            mode=mode if isinstance(mode, str) else None,
            block_on_uncertainty=bou,
        )

        entries: dict[str, _PolicyEntry] = {}
        scope_label = "global" if scope == "global" else f"flavor:{scope_value or ''}"
        for raw_entry in doc.get("entries") or []:
            fp = str(raw_entry.get("fingerprint", ""))
            if not fp:
                continue
            server_url = str(raw_entry.get("server_url", ""))
            entries[fp] = _PolicyEntry(
                entry_id=str(raw_entry.get("id", "")),
                fingerprint=fp,
                server_url=server_url,
                addresses=_entry_addresses(server_url, os.environ),
                server_name=str(raw_entry.get("server_name", "")),
                entry_kind=str(raw_entry.get("entry_kind", "allow")),
                enforcement=raw_entry.get("enforcement"),
                policy_id=policy_id,
                scope=scope_label,
            )
        return header, entries

    # ------------------------------------------------------------------
    # Evaluate
    # ------------------------------------------------------------------

    def evaluate(
        self,
        server_url: Address,
        server_name: str,
        kind: Kind = "entry",
        env: Mapping[str, str] | None = None,
        *,
        reported: bool = False,
    ) -> MCPPolicyDecision:
        """Apply the resolution algorithm (flavor entry → global entry
        → global-mode default) to the cached policy.

        ``server_url`` is the server's address as it was given to whoever
        connects to it, and ``kind`` what that text is. ``env`` is that
        program's environment, when it is another one that expands the
        references in the address itself (Claude Code); without it a URL is
        taken as it is, being the one a transport of this process opens.

        Entries match on the server's address alone: the server name
        is display metadata (it still feeds the decision's fingerprint),
        so a server that reports a different name, or none, cannot step
        around an entry for its URL. When a scope holds several entries
        for one URL the most restrictive wins.

        A command with a credential among its arguments has two forms (see
        :func:`_server_addresses`), and an entry can be for either. Each is
        resolved for itself, and where entries of both decide, the stricter
        decision holds.

        ``reported`` says that ``server_name`` is what the server itself
        reports (:data:`UNNAMED_SERVER` for one that reports nothing), and not
        the key it has in a configuration. A deny entry for that name,
        ``named://unidentified/<name>``, then applies whatever the address is:
        whether the sensor knows one depends on how the application connects.
        The name's entries are resolved like an address's, the flavor's before
        the global policy's, and can only make the decision stricter: an allow
        entry for the name allows nothing but a server that has no other
        address, since any server can report any name.

        Returns the canonical decision the emit path acts on directly —
        the sensor enforces as configured, with no soft-launch override.
        """
        addresses = _server_addresses(server_url, kind, env)
        name = match_form(unidentified(server_name), "entry", None) if reported else None
        if name in addresses:
            name = None  # then its entries, an allow too, are found by the address
        fp = fingerprint_short(shown_form(server_url, kind, server_name, env), server_name)

        def may_name_it(entry: _PolicyEntry) -> bool:
            # Nobody can say which server an unreadable URL is, so it may be any
            # that a deny entry names, and an allow entry says nothing about it.
            return entry.entry_kind != "allow" and entry_may_be_url(
                entry.server_url, os.environ if env is None else env
            )

        with self._lock:
            default = self._mode_default_decision(fp)
            by_name = self._entry_decisions(lambda entry: name in entry.addresses, fp)
            if not addresses:
                found = [*self._entry_decisions(may_name_it, fp), default]
                decision = replace(_strictest(found), unreadable=True)
            else:
                # Of each form what the most specific scope decides.
                found = [
                    decided[0]
                    for address in addresses
                    if (decided := self._entry_decisions(_is_for(address, env), fp))
                ]
                decision = _strictest(found) if found else default
        # An allow is never the stricter one: an allow by name leaves the decision as it is.
        return _strictest([decision, *by_name[:1]])

    def _entry_decisions(
        self, applies: Callable[[_PolicyEntry], bool], fp: str
    ) -> list[MCPPolicyDecision]:
        """What the entries that apply decide, the flavor's before the global
        policy's. The caller holds the lock."""
        found: list[MCPPolicyDecision] = []
        if entry := _strictest_entry(self._flavor_entries, applies):
            found.append(_decision_from_entry(entry, "flavor_entry", fp))
        if entry := _strictest_entry(self._global_entries, applies):
            found.append(_decision_from_entry(entry, "global_entry", fp))
        return found

    def _mode_default_decision(self, fp: str) -> MCPPolicyDecision:
        """Mode-default fall-through (no entry matched). Three sub-cases:

        - cache populated + global allowlist → block
        - cache populated + global blocklist → allow
        - cache empty (preflight failed) + local_failsafe=True → block
        - cache empty + local_failsafe=False → allow (Rule 28 fail-open)
        """
        flavor_bou = self._flavor.block_on_uncertainty if self._flavor else False

        if not self._populated:
            # Cache miss + control plane unreachable. Local failsafe
            # decides; default is fail-open.
            decision: Decision = "block" if self._local_failsafe else "allow"
            return MCPPolicyDecision(
                decision=decision,
                decision_path="mode_default",
                # No policy row made this block; "local" is the id of the
                # sensor's own thresholds too (core/policy.py). Ingestion
                # rejects a policy event with an empty policy_id. An
                # allow emits no policy event.
                policy_id="local" if self._local_failsafe else "",
                scope="local_failsafe" if self._local_failsafe else "fail_open",
                fingerprint=fp,
                block_on_uncertainty=self._local_failsafe,
            )

        global_mode = self._global.mode if self._global else None
        global_id = self._global.policy_id if self._global else ""

        if global_mode == "allowlist":
            scope_attribution = "global"
            if flavor_bou and self._flavor is not None:
                scope_attribution = f"flavor:{self._flavor.scope_value or ''}"
            return MCPPolicyDecision(
                decision="block",
                decision_path="mode_default",
                policy_id=global_id,
                scope=scope_attribution,
                fingerprint=fp,
                block_on_uncertainty=flavor_bou,
            )
        # blocklist mode (or no mode set — treat as permissive)
        return MCPPolicyDecision(
            decision="allow",
            decision_path="mode_default",
            policy_id=global_id,
            scope="global",
            fingerprint=fp,
            block_on_uncertainty=False,
        )

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def snapshot_identity(self) -> dict[str, Any]:
        """Identity-only snapshot of the cached
        policy state for the session_start payload's policy_snapshot
        block. Returns empty dict when the cache hasn't populated
        (preflight failed) — caller's session_start emission omits
        the mcp section in that case."""
        with self._lock:
            if not self._populated:
                return {}
            out: dict[str, Any] = {}
            if self._global is not None and self._global.policy_id:
                out["global_policy_id"] = self._global.policy_id
            if self._flavor is not None and self._flavor.policy_id:
                out["flavor_policy_id"] = self._flavor.policy_id
                if self._flavor.scope_value:
                    out["flavor"] = self._flavor.scope_value
            return out

    def known_servers(self) -> list[tuple[str, str]]:
        """Return ``[(server_url, server_name)]``, as the API stores
        them, for every entry across both policies."""
        out: list[tuple[str, str]] = []
        with self._lock:
            for entry in self._flavor_entries.values():
                out.append((entry.server_url, entry.server_name))
            for entry in self._global_entries.values():
                out.append((entry.server_url, entry.server_name))
        return out

    def lookup_known_name(self, server_url: Address, kind: Kind = "entry") -> str | None:
        """Return the policy-registered server_name for a server's
        address (see :meth:`evaluate`), or None when no policy entry
        matches it. Used to drive the
        ``mcp_server_name_changed`` event when the agent's declared
        name disagrees with the policy's recorded name.
        """
        addresses = _server_addresses(server_url, kind, None)
        with self._lock:
            for entry in (*self._flavor_entries.values(), *self._global_entries.values()):
                if not entry.addresses.isdisjoint(addresses):
                    return entry.server_name
        return None

    def is_populated(self) -> bool:
        """True when a policy (global or flavor) is in force. Used by the
        test suite and by the diagnostic ``get_status`` path."""
        with self._lock:
            return self._populated


# Restrictiveness rank of an entry's decision; higher is stricter. The
# plugin ranks the same way. The API's resolve endpoint puts an
# interactive deny just below a block; here it counts as a block.
_DECISION_RANK: dict[str, int] = {"allow": 0, "warn": 1, "block": 2}


def _server_addresses(
    server_url: Address, kind: Kind, env: Mapping[str, str] | None
) -> tuple[str, ...]:
    """The forms of a server's address that an entry can be for (see
    :meth:`MCPPolicyCache.evaluate`): its match form, and for a command with a
    credential in it its replaced form, as an entry is stored that was typed
    for it. An entry that version 0.12.2 or earlier stored has the credential.
    Empty for an unreadable URL."""
    if env is None and kind != "url":
        env = os.environ
    form = match_form(server_url, kind, env)
    if form is None:
        return ()
    if not form.startswith("stdio://"):
        return (form,)
    # A text has its references expanded by now, which is done once.
    replaced = (
        replaced_form(form, None) if isinstance(server_url, str) else replaced_form(server_url, env)
    )
    return (form,) if replaced is None else (form, replaced)


def _is_for(address: str, env: Mapping[str, str] | None) -> Callable[[_PolicyEntry], bool]:
    return lambda entry: address in entry.addresses_in(env)


def _entry_addresses(server_url: str, env: Mapping[str, str]) -> frozenset[str]:
    """The match forms of the servers an entry can name in ``env``; empty
    for a URL that cannot be read there."""
    forms = (match_form(text, "entry", env) for text in entry_texts(server_url))
    return frozenset(form for form in forms if form is not None)


def _strictest(decisions: list[MCPPolicyDecision]) -> MCPPolicyDecision:
    """The most restrictive one; of equals the first, so an entry comes before
    the mode's default, and a server's address before its name."""
    return max(decisions, key=lambda decision: _DECISION_RANK[decision.decision])


def _strictest_entry(
    entries: dict[str, _PolicyEntry],
    applies: Callable[[_PolicyEntry], bool],
) -> _PolicyEntry | None:
    """The most restrictive of one scope's entries that apply, or None.
    Ties keep the entry seen first."""
    return max(
        filter(applies, entries.values()),
        key=lambda entry: _DECISION_RANK[_entry_decision(entry)],
        default=None,
    )


def _entry_decision(entry: _PolicyEntry) -> Decision:
    """The decision an entry yields: allow, or the deny's enforcement
    (warn / block; a bare or interactive deny blocks)."""
    if entry.entry_kind == "allow":
        return "allow"
    if entry.enforcement == "warn":
        return "warn"
    return "block"


def _decision_from_entry(
    entry: _PolicyEntry,
    decision_path: DecisionPath,
    fingerprint: str,
) -> MCPPolicyDecision:
    decision = _entry_decision(entry)
    return MCPPolicyDecision(
        decision=decision,
        decision_path=decision_path,
        policy_id=entry.policy_id,
        scope=entry.scope,
        fingerprint=fingerprint,
        block_on_uncertainty=False,
        matched_entry_id=entry.entry_id or None,
        matched_entry_label=entry.server_name or None,
    )
