"""Local token budget enforcement cache.

Holds both local (init() limit) and server-side policy thresholds.
Local limits fire WARN only -- never BLOCK or DEGRADE.
Server thresholds can fire any action.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from flightdeck_sensor.core.types import POLICY_FROM_SERVER, PolicyDecision

_DEFAULT_WARN_AT_PCT = 80
_DEFAULT_DEGRADE_AT_PCT = 90
_DEFAULT_BLOCK_AT_PCT = 100


@dataclass
class PolicyResult:
    """Result of a policy check, including which source triggered it.

    Carries ``policy_id`` and
    ``matched_policy_scope`` so the sensor's _pre_call emission can
    populate the shared ``policy_decision`` block. Local-source
    results use ``policy_id="local"`` + ``matched_policy_scope=
    "local_failsafe"`` because the local threshold has no API-side
    policy row; server-source results carry the policy_id + scope
    from the API's effective-policy response.
    """

    decision: PolicyDecision
    source: str | None = None  # "local" or "server", None for ALLOW
    policy_id: str | None = None
    matched_policy_scope: str | None = None
    # The model a DEGRADE swaps to, None on every other decision.
    degrade_to: str | None = None


class PolicyCache:
    """Thread-safe local cache of the token budget policy.

    Evaluates both local (from ``init(limit=...)``) and server-side
    thresholds.  Local thresholds only fire WARN -- never BLOCK or DEGRADE.
    Most-restrictive-wins: whichever threshold fires first takes effect.
    """

    def __init__(
        self,
        token_limit: int | None = None,
        warn_at_pct: int = _DEFAULT_WARN_AT_PCT,
        degrade_at_pct: int = _DEFAULT_DEGRADE_AT_PCT,
        block_at_pct: int = _DEFAULT_BLOCK_AT_PCT,
        degrade_to: str | None = None,
        local_limit: int | None = None,
        local_warn_at: float = 0.8,
    ) -> None:
        # Server-side thresholds
        self.token_limit = token_limit
        self.warn_at_pct = warn_at_pct
        self.degrade_at_pct = degrade_at_pct
        self.block_at_pct = block_at_pct
        self.degrade_to = degrade_to

        # Local thresholds (WARN-only)
        self.local_limit = local_limit
        self.local_warn_at = local_warn_at

        # API-side policy identity captured at
        # preflight + on every policy_update directive. Sensor-side
        # _pre_call emissions stamp these onto the shared
        # policy_decision block. None when no server-side policy is
        # in effect (deployment without a configured policy row).
        self.policy_id: str | None = None
        self.matched_policy_scope: str | None = None

        self._server_warned = False
        self._local_warned = False
        # Set when the server delivers a DEGRADE directive via the
        # response envelope. Bypasses the threshold check below: once
        # the server has explicitly told the sensor to degrade, every
        # subsequent call uses degrade_to regardless of token usage.
        # Cleared by ``update`` (which is
        # called for POLICY_UPDATE directives) so a fresh policy can
        # un-stick the forced state if the server retracts the degrade.
        self._forced_degrade = False
        # The policy that degrade comes from, which the server names; not
        # always the one fetched.
        self._degrade_policy_id = POLICY_FROM_SERVER
        self._degrade_policy_scope = POLICY_FROM_SERVER
        self._lock = threading.Lock()

    def check(
        self, tokens_used: int, estimated: int, child_degrade: PolicyResult | None = None
    ) -> PolicyResult:
        """Evaluate all thresholds against *tokens_used* + *estimated*.

        Server-side thresholds can return BLOCK, DEGRADE, or WARN.
        Local thresholds only return WARN (never BLOCK/DEGRADE).
        Most-restrictive fires first within each source.

        A forced degrade (set by ``set_degrade_model`` after a DEGRADE
        directive arrives from the server) bypasses the threshold
        evaluation entirely -- once the server has explicitly told the
        sensor to swap models, every subsequent call uses the
        degraded model regardless of token usage.

        ``child_degrade`` is the degrade in force on the sub-agent making
        the call, if any. The run's block comes before it, and it comes
        before the run's own degrade; its model wins over the run's.
        """
        projected = tokens_used + estimated

        with self._lock:
            # Forced degrade short-circuit. The server has told us
            # explicitly to swap; thresholds are not consulted because
            # they may be unset (e.g. preflight policy fetch failed).
            if self._forced_degrade and self.degrade_to:
                return child_degrade or PolicyResult(
                    PolicyDecision.DEGRADE,
                    source="server",
                    policy_id=self._degrade_policy_id,
                    matched_policy_scope=self._degrade_policy_scope,
                    degrade_to=self.degrade_to,
                )

            # Server-side evaluation (can BLOCK/DEGRADE/WARN)
            pct: int | None = None
            if self.token_limit is not None and self.token_limit > 0:
                pct = (projected * 100) // self.token_limit

            if pct is not None and pct >= self.block_at_pct:
                return PolicyResult(
                    PolicyDecision.BLOCK,
                    source="server",
                    policy_id=self.policy_id,
                    matched_policy_scope=self.matched_policy_scope,
                )

            if child_degrade is not None:
                return child_degrade

            if pct is not None and pct >= self.degrade_at_pct:
                return PolicyResult(
                    PolicyDecision.DEGRADE,
                    source="server",
                    policy_id=self.policy_id,
                    matched_policy_scope=self.matched_policy_scope,
                    degrade_to=self.degrade_to,
                )

            if pct is not None and pct >= self.warn_at_pct and not self._server_warned:
                self._server_warned = True
                return PolicyResult(
                    PolicyDecision.WARN,
                    source="server",
                    policy_id=self.policy_id,
                    matched_policy_scope=self.matched_policy_scope,
                )

            # Local evaluation (WARN-only). policy_id =
            # "local" + scope = "local_failsafe" so the shared
            # policy_decision block stays self-describing on the
            # wire (operators see source=local + scope=local_failsafe
            # and know this didn't come from the control plane).
            if self.local_limit is not None and self.local_limit > 0:
                threshold = int(self.local_limit * self.local_warn_at)
                if projected >= threshold and not self._local_warned:
                    self._local_warned = True
                    return PolicyResult(
                        PolicyDecision.WARN,
                        source="local",
                        policy_id="local",
                        matched_policy_scope="local_failsafe",
                    )

            return PolicyResult(PolicyDecision.ALLOW)

    def set_degrade_model(
        self,
        model: str,
        policy_id: str = POLICY_FROM_SERVER,
        scope: str = POLICY_FROM_SERVER,
    ) -> None:
        """Set the model to degrade to and arm the forced-degrade flag.
        ``policy_id`` and ``scope`` are the policy's the degrade comes from,
        for the decisions of the calls it applies to.

        Called by ``Session._apply_directive`` when a DEGRADE directive
        arrives from the server. The forced flag makes ``check`` return
        DEGRADE on every subsequent call; the next ``_pre_call`` swaps
        the request kwargs to use the degraded model.
        """
        with self._lock:
            self.degrade_to = model
            self._degrade_policy_id = policy_id
            self._degrade_policy_scope = scope
            self._forced_degrade = True

    def update(self, policy_dict: dict[str, Any]) -> None:
        """Atomically replace server-side fields from a directive payload.

        Captures ``policy_id`` and the resolved
        ``matched_policy_scope`` (built from ``scope`` + optional
        ``scope_value``) when present in the dict. Both are passed
        through verbatim by the preflight policy fetch and by
        ``policy_update`` directives.
        """
        with self._lock:
            self.token_limit = policy_dict.get("token_limit", self.token_limit)
            # A null threshold is one the policy does not set: ``check``
            # compares with each of them, so the one in force stays.
            for name in ("warn_at_pct", "degrade_at_pct", "block_at_pct"):
                threshold = policy_dict.get(name)
                if threshold is not None:
                    setattr(self, name, threshold)
            self.degrade_to = policy_dict.get("degrade_to", self.degrade_to)
            if "policy_id" in policy_dict:
                self.policy_id = policy_dict["policy_id"]
            if "matched_policy_scope" in policy_dict:
                self.matched_policy_scope = policy_dict["matched_policy_scope"]
            self._server_warned = False
            # Clear the forced-degrade flag so a fresh policy update can
            # un-stick the state if the server retracts the degrade.
            self._forced_degrade = False
