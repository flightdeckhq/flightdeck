import { Info } from "lucide-react";
import type { AgentSummary } from "@/lib/types";
import type { ListedAgent } from "@/lib/agent-listing";
import type { AgentSortColumn, SortState } from "@/lib/agents-sort";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { ErrorBoundary, ErrorNotice } from "@/components/ui/error-boundary";
import { AgentTableRow } from "./AgentTableRow";

interface AgentTableProps {
  /** The page's rows, each family's head followed by its sub-agents. */
  rows: ListedAgent[];
  /** The place of the first row among the ``total`` agents that match. */
  offset: number;
  total: number;
  /** An answer is on its way; the rows are the last one's. */
  loading: boolean;
  /** Why the last request failed, or null. */
  error: string | null;
  sort: SortState;
  onSort: (column: AgentSortColumn) => void;
  /** Turn to the page that holds the agent at ``offset``. */
  onTurnTo: (offset: number) => void;
  /** Row click — host page opens the agent drawer. */
  onOpenDrawer: (agent: AgentSummary) => void;
  /** Status-badge click on a row — host page mounts the
   *  per-agent swimlane modal. */
  onOpenSwimlaneModal: (agent: AgentSummary) => void;
}

interface ColumnSpec {
  column: AgentSortColumn;
  label: string;
  /** Visual alignment of the header cell. KPI columns read
   *  left-aligned: the operator scans the numeric total first and
   *  the sparkline tile follows immediately to the right, so the
   *  number lands at the left edge of the cell beneath a
   *  left-aligned header. The primitive supports ``align="right"``
   *  for tables where the cell content reads right-anchored, but
   *  the Agents KPI layout is left by convention. */
  align?: "left" | "right";
}

// STATUS sits second so the operator's eye lands on the
// rolled-up state immediately after the identity column, and the
// chip's hover affordance draws attention to it as a clickable
// shortcut into the per-agent swimlane modal. State stays the
// default sort. The trailing actions cell (rendered after Last
// seen) keeps only the Events shortcut; the duplicate status
// badge that historically lived there is retired now that the
// chip is its own column.
const COLUMNS: ColumnSpec[] = [
  { column: "agent_name", label: "Agent" },
  { column: "state", label: "Status" },
  { column: "topology", label: "Topology" },
  { column: "tokens_7d", label: "Tokens (7d)" },
  { column: "latency_p95_7d", label: "Latency p95 (7d)" },
  { column: "errors_7d", label: "Errors (7d)" },
  { column: "sessions_7d", label: "Sessions (7d)" },
  { column: "cost_usd_7d", label: "Cost (7d)" },
  { column: "last_seen_at", label: "Last seen" },
];

/** The Agents table: renders the page of the listing it is given. The API
 *  sorts, groups the families and cuts the pages. */
export function AgentTable({
  rows,
  offset,
  total,
  loading,
  error,
  sort,
  onSort,
  onTurnTo,
  onOpenDrawer,
  onOpenSwimlaneModal,
}: AgentTableProps) {
  const end = offset + rows.length;
  const hasPrev = offset > 0;
  const hasNext = end < total;

  return (
    <div data-testid="agent-table-wrapper">
      <Table data-testid="agent-table">
        {/* One TooltipProvider for the whole header row — Radix
            renders no DOM node, so it does not break the table's
            thead/tbody structure, and it is not recreated per-`<th>`
            on every sort re-render. */}
        <TooltipProvider>
          <TableHeader>
            <TableRow>
              {COLUMNS.map((col) => {
                const isActive = sort.column === col.column;
                const arrow = isActive
                  ? sort.direction === "asc"
                    ? "↑"
                    : "↓"
                  : "";
                return (
                  <TableHead
                    key={col.column}
                    align={col.align}
                    data-testid={`agent-table-th-${col.column}`}
                    data-sort-active={isActive ? "true" : undefined}
                    data-sort-direction={isActive ? sort.direction : undefined}
                    aria-sort={
                      isActive
                        ? sort.direction === "asc"
                          ? "ascending"
                          : "descending"
                        : "none"
                    }
                    tabIndex={0}
                    className="cursor-pointer select-none"
                    onClick={() => onSort(col.column)}
                    onKeyDown={(e) => {
                      // Enter / Space sort the column — `<th>` is not
                      // in the tab order or keyboard-actionable by
                      // default, so the explicit tabIndex + handler
                      // give keyboard users parity with the click.
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        onSort(col.column);
                      }
                    }}
                  >
                    {col.label}
                    {col.column === "cost_usd_7d" && (
                      // Info affordance for the estimated-cost
                      // semantics. The trigger stops click /
                      // keydown propagation so hovering or
                      // focusing the icon never toggles the
                      // column sort — the sort stays driven by
                      // the rest of the `<th>`.
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span
                            data-testid="agent-table-cost-info"
                            tabIndex={0}
                            aria-label="About cost estimation"
                            className="ml-1 inline-flex align-middle cursor-help"
                            onClick={(e) => e.stopPropagation()}
                            onKeyDown={(e) => e.stopPropagation()}
                          >
                            <Info
                              size={12}
                              className="text-text-muted"
                              aria-hidden="true"
                            />
                          </span>
                        </TooltipTrigger>
                        <TooltipContent>
                          Metered spend: the cost a client reported,
                          or an estimate from list prices.
                          Subscription calls have no per-call cost, so
                          an agent with only those shows Subscription.
                          A * marks a total that leaves out models
                          with no price.
                        </TooltipContent>
                      </Tooltip>
                    )}
                    {arrow && (
                      <span
                        className="ml-1 text-accent"
                        aria-hidden="true"
                      >
                        {arrow}
                      </span>
                    )}
                  </TableHead>
                );
              })}
              {/* Actions column — not in COLUMNS (not sortable), but
                  data rows render a trailing cell for the Events
                  shortcut. The header is required so screen readers
                  enumerate every column and the empty-state cell's
                  colSpan stays aligned. */}
              <TableHead
                align="right"
                aria-label="Actions"
                data-testid="agent-table-th-actions"
              />
            </TableRow>
          </TableHeader>
        </TooltipProvider>
        <TableBody>
          {/* Above the rows, which the answer before the failed request
              leaves in the table. */}
          {error && !loading && (
            <TableRow data-testid="agent-table-error">
              <TableCell
                colSpan={COLUMNS.length + 1}
                align="center"
                className="py-8 text-danger"
              >
                {error}
              </TableCell>
            </TableRow>
          )}
          {rows.map(({ agent: a, rootId }) => (
            <ErrorBoundary
              key={a.agent_id}
              resetKey={a.agent_id}
              fallback={(error) => (
                <TableRow>
                  <TableCell colSpan={COLUMNS.length + 1}>
                    <ErrorNotice kind="row" {...error} />
                  </TableCell>
                </TableRow>
              )}
            >
              <AgentTableRow
                agent={a}
                isFamilyDescendant={rootId !== null}
                onOpenDrawer={onOpenDrawer}
                onOpenSwimlaneModal={onOpenSwimlaneModal}
              />
            </ErrorBoundary>
          ))}
          {rows.length === 0 && (loading || !error) && (
            <TableRow data-testid={loading ? "agent-table-loading" : "agent-table-empty"}>
              {/* +1 spans the trailing actions column whose header
                  lives outside COLUMNS (the row renders an extra
                  cell for the Events shortcut). */}
              <TableCell
                colSpan={COLUMNS.length + 1}
                align="center"
                className="py-8 text-(--muted-text) text-[13px]"
              >
                {loading ? "Loading agents…" : "No agents match the active filters."}
              </TableCell>
            </TableRow>
          )}
        </TableBody>
      </Table>
      {(hasPrev || hasNext) && (
        <div
          data-testid="agent-table-pagination"
          className="flex items-center justify-between px-3 py-2 border-t border-border-subtle text-[11px] text-(--muted-text) font-mono"
        >
          {/* A page holds whole families, so pages differ in length and
              the range follows from the rows shown. */}
          <span data-testid="agent-table-pagination-counts">
            {offset + 1}-{end} of {total}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              data-testid="agent-table-page-prev"
              disabled={!hasPrev}
              onClick={() => onTurnTo(offset - 1)}
              className="text-[11px] px-2 py-0.5 rounded-xs border border-border bg-transparent text-text disabled:text-(--muted-text) disabled:cursor-not-allowed cursor-pointer"
            >
              ← Prev
            </button>
            <button
              type="button"
              data-testid="agent-table-page-next"
              disabled={!hasNext}
              onClick={() => onTurnTo(end)}
              className="text-[11px] px-2 py-0.5 rounded-xs border border-border bg-transparent text-text disabled:text-(--muted-text) disabled:cursor-not-allowed cursor-pointer"
            >
              Next →
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
