import type { SessionState } from "@/lib/types";

/** Compact session/agent state chip. Active runs get the tint and
 *  the label colour the run drawer's state badge has, which reads
 *  over it in both themes; every other state gets a neutral
 *  surface tint.
 *  Shared by AgentRow + SessionRow in SearchResults so a
 *  "stale" agent and a "stale" run read identically.
 *
 *  state="" (no rolled-up state for an agent with no sessions)
 *  renders null — the row simply omits the chip in that case.
 */
const ACTIVE_STATE: SessionState = "active";

export function StateChip({ state }: { state: SessionState | "" }) {
  if (!state) return null;
  const isActive = state === ACTIVE_STATE;
  return (
    <span
      className={`rounded px-1.5 py-0.5 text-[11px] font-medium ${
        isActive
          ? "bg-[color-mix(in_srgb,var(--success)_15%,transparent)] text-(--success-badge-text)"
          : "bg-surface-hover text-(--muted-text)"
      }`}
    >
      {state}
    </span>
  );
}
