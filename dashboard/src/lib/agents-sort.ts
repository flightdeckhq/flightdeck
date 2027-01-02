/**
 * Sortable column keys on the `/agents` table, by the names
 * `GET /v1/agents/families` sorts by. The sparkline tile
 * columns share the column's numeric total as the sort key — the
 * sparkline shape itself is visual-only and not a sortable axis.
 */
export type AgentSortColumn =
  | "agent_name"
  | "topology"
  | "tokens_7d"
  | "latency_p95_7d"
  | "errors_7d"
  | "sessions_7d"
  | "cost_usd_7d"
  | "last_seen_at"
  | "state";

export type SortDirection = "asc" | "desc";

export interface SortState {
  column: AgentSortColumn;
  direction: SortDirection;
}

/**
 * Toggle the sort direction. The convention: clicking the
 * already-active column flips direction; clicking a different
 * column resets to the column's default direction.
 */
export function toggleSort(
  current: SortState,
  next: AgentSortColumn,
): SortState {
  if (current.column === next) {
    return { column: next, direction: current.direction === "asc" ? "desc" : "asc" };
  }
  return { column: next, direction: defaultDirection(next) };
}

/**
 * Default direction per column. Numeric / time columns default
 * DESC ("biggest first"); textual columns default ASC.
 */
function defaultDirection(column: AgentSortColumn): SortDirection {
  switch (column) {
    case "agent_name":
      return "asc";
    case "topology":
      return "asc";
    default:
      return "desc";
  }
}
