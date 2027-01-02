import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { CustomDirective, FlavorSummary, FeedEvent } from "@/lib/types";
import type { ContextFacets, ContextFilters } from "@/types/context";
import {
  truncateSessionId,
  getDirectiveResultColor,
  getDirectiveBadge,
  eventBadgeConfig,
  getEventDetail,
} from "@/lib/events";
import {
  FLEET_SIDEBAR_MIN_WIDTH,
  FLEET_SIDEBAR_MAX_WIDTH,
  FLEET_SIDEBAR_DEFAULT_WIDTH,
  FLEET_SIDEBAR_WIDTH_KEY,
  FLEET_PILL_HIDE_MIN_WIDTH,
} from "@/lib/constants";
import {
  Dialog,
  DialogTrigger,
  DialogContent,
  DialogTitle,
  DialogClose,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { SessionStateBar } from "./SessionStateBar";
import { createDirective } from "@/lib/api";
import { SHUTDOWN_GRACE_PERIOD_MS, SUCCESS_MESSAGE_DISPLAY_MS } from "@/lib/constants";
import {
  flavorHasDirectiveCapableSession,
  hasLiveCustomDirectiveSession,
  runCountLabel,
  stoppableSessions,
} from "@/lib/directives";
import { ClaudeCodeLogo } from "@/components/ui/claude-code-logo";
import { CodingAgentBadge } from "@/components/ui/coding-agent-badge";
import { AgentType, ClientType } from "@/lib/agent-identity";
import { DirectiveCard } from "@/components/directives/DirectiveCard";
import { FacetIcon } from "@/components/facets/FacetIcon";
import { ClientTypePill } from "@/components/facets/ClientTypePill";
import { TelemetrySourcePill } from "@/components/facets/TelemetrySourcePill";
import { TruncatedText } from "@/components/ui/TruncatedText";
import { ErrorBoundary, ErrorNotice } from "@/components/ui/error-boundary";
import { useFleetStore } from "@/store/fleet";
import { OctagonX, X, Zap } from "lucide-react";

/**
 * Per-state session counts. Computed by Fleet.tsx via useMemo from
 * the live flavors array so the SESSION STATES sidebar updates on
 * every WebSocket fleet update. (FIX 1)
 */
export interface SessionStateCounts {
  active: number;
  idle: number;
  stale: number;
  closed: number;
  lost: number;
}

interface FleetPanelProps {
  flavors: FlavorSummary[];
  /**
   * Pre-computed live session state counts. When provided, the
   * sidebar reads from this prop directly rather than recomputing
   * from flavors -- this guarantees the counts stay in sync with
   * the flavors prop on every render. Optional so existing tests
   * that pass only flavors continue to work.
   */
  sessionStateCounts?: SessionStateCounts;
  /**
   * Sum of tokens_total across every event in the currently selected
   * time range. Optional so existing tests that pre-date the scoped
   * Tokens row continue to compile -- when omitted the row shows 0.
   */
  tokensInRange?: number;
  /**
   * Currently selected time range label, used as the suffix on the
   * Tokens row label ("Tokens (1h)").
   */
  timeRange?: string;
  onFlavorClick?: (flavor: string) => void;
  activeFlavorFilter?: string | null;
  directiveEvents?: FeedEvent[];
  /**
   * Recent policy enforcement events (policy_warn / policy_block /
   * policy_degrade). Mirrors directiveEvents -- the parent passes the
   * top 5 newest-first slice. When empty the POLICY EVENTS header AND
   * body are both hidden, matching DIRECTIVE ACTIVITY's behaviour so
   * the sidebar only carries operational sections that have something
   * to show.
   */
  policyEvents?: FeedEvent[];
  /**
   * Runtime context facets aggregated by the fleet API across every
   * non-terminal session. Powers the CONTEXT sidebar filter panel.
   */
  contextFacets?: ContextFacets;
  /** Currently-selected context filter values, keyed by facet name. */
  contextFilters?: ContextFilters;
  /** Toggle a single (key, value) selection. */
  onContextFilter?: (key: string, value: string) => void;
  /** Clear all context filter selections. */
  onClearContext?: () => void;
  children?: React.ReactNode;
}

export function FleetPanel({
  flavors,
  sessionStateCounts,
  tokensInRange = 0,
  timeRange,
  onFlavorClick,
  activeFlavorFilter,
  directiveEvents = [],
  policyEvents = [],
  contextFacets = {},
  contextFilters = {},
  onContextFilter,
  onClearContext,
  children,
}: FleetPanelProps) {
  const totalSessions = flavors.reduce((s, f) => s + f.session_count, 0);
  const totalActive = flavors.reduce((s, f) => s + f.active_count, 0);

  // Read the fleet-wide custom directive list from the store and
  // index it by flavor so each FlavorItem can show a "Directives"
  // button only when its flavor actually has directives registered.
  const customDirectives = useFleetStore((s) => s.customDirectives);
  const customDirectivesByFlavor = useMemo(() => {
    // A Map, because clients name the flavors: a plain object also has a
    // member named `constructor`.
    const map = new Map<string, CustomDirective[]>();
    for (const d of customDirectives) {
      const known = map.get(d.flavor);
      if (known) known.push(d);
      else map.set(d.flavor, [d]);
    }
    return map;
  }, [customDirectives]);

  // Resizable sidebar width, persisted to localStorage. Lazy init
  // reads the stored value, falls back to the default on missing /
  // invalid / out-of-range / storage-unavailable, and clamps any
  // legitimate value to [MIN, MAX] so a stale entry can't break the
  // layout. See constants.ts for the threshold rationale.
  const [sidebarWidth, setSidebarWidth] = useState<number>(() => {
    try {
      const stored = localStorage.getItem(FLEET_SIDEBAR_WIDTH_KEY);
      if (stored == null) return FLEET_SIDEBAR_DEFAULT_WIDTH;
      const n = parseInt(stored, 10);
      if (Number.isNaN(n)) return FLEET_SIDEBAR_DEFAULT_WIDTH;
      return Math.min(
        FLEET_SIDEBAR_MAX_WIDTH,
        Math.max(FLEET_SIDEBAR_MIN_WIDTH, n),
      );
    } catch {
      return FLEET_SIDEBAR_DEFAULT_WIDTH;
    }
  });

  // Mirror width into a ref so handleResizeStart can read the
  // current value at drag-start without depending on it and
  // rebinding the handler every frame. Same trick Timeline uses.
  const sidebarWidthRef = useRef(sidebarWidth);
  useEffect(() => {
    sidebarWidthRef.current = sidebarWidth;
  }, [sidebarWidth]);

  const handleResizeStart = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      // Pointer Events rather than mouse events. Firefox aborts a
      // global ``mousemove`` drag the moment its text-selection
      // heuristic kicks in over any text-bearing ancestor (the
      // sidebar's flavor / agent labels) — ``e.preventDefault()`` on
      // mousedown isn't sufficient because Firefox restarts the
      // selection on the first ``mousemove`` it gets to itself.
      // Pointer events sit in a separate event class that bypasses
      // text-selection heuristics in every modern browser. Same fix
      // applied in ``components/timeline/Timeline.tsx`` and
      // ``pages/Investigate.tsx``.
      e.preventDefault();
      const startX = e.clientX;
      const startWidth = sidebarWidthRef.current;

      const onMove = (ev: PointerEvent) => {
        const delta = ev.clientX - startX;
        const next = Math.min(
          FLEET_SIDEBAR_MAX_WIDTH,
          Math.max(FLEET_SIDEBAR_MIN_WIDTH, startWidth + delta),
        );
        setSidebarWidth(next);
      };

      const onUp = () => {
        document.removeEventListener("pointermove", onMove);
        document.removeEventListener("pointerup", onUp);
        document.removeEventListener("pointercancel", onUp);
        // Supervisor-specified: persist on release only, not on every
        // move, to avoid localStorage write thrash during a drag.
        try {
          localStorage.setItem(
            FLEET_SIDEBAR_WIDTH_KEY,
            String(sidebarWidthRef.current),
          );
        } catch {
          /* storage unavailable -- width applies for this session */
        }
      };

      document.addEventListener("pointermove", onMove);
      document.addEventListener("pointerup", onUp);
      document.addEventListener("pointercancel", onUp);
    },
    [],
  );

  return (
    <div
      className="relative flex shrink-0 flex-col overflow-y-auto overflow-x-hidden"
      style={{
        width: sidebarWidth,
        background: "var(--surface)",
        borderRight: "1px solid var(--border)",
      }}
      data-testid="fleet-sidebar"
    >
      {/* Fleet Overview */}
      <div className="px-3 pb-2 pt-4 text-xs font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--text-secondary)" }}>
        Fleet Overview
      </div>
      {/* Fleet Overview. The Tokens row is scoped to the currently
          selected time range -- the label suffix ("(1h)") makes the
          time qualifier explicit so the number can't be misread as
          an all-time fleet total. Updates automatically as the user
          changes the time range upstream because feedEvents
          repopulates from the new historical fetch. */}
      <div className="space-y-1 px-3 pb-3">
        <SidebarRow label="Agents" value={flavors.length} />
        <SidebarRow label="Runs" value={totalSessions} />
        <SidebarRow label="Active" value={totalActive} valueColor="var(--status-active)" />
        <SidebarRow
          label={timeRange ? `Tokens (${timeRange})` : "Tokens"}
          value={tokensInRange.toLocaleString()}
        />
      </div>

      {/* Session States */}
      <div
        className="flex items-baseline gap-2 px-3 pb-2 pt-2 text-xs font-semibold uppercase tracking-[0.06em]"
        style={{ color: "var(--text-secondary)" }}
      >
        <span>Run States</span>
        {/* Windowing hint so the sum of state counts vs. the lifetime
            ``total_sessions`` figure elsewhere is not mysterious.
            Controlled by ``SWIMLANE_LOOKBACK_MS`` in the fleet store.
            The swimlane header counts and the per-agent "X active"
            values all use the same window. */}
        <span
          className="text-[10px] font-normal normal-case tracking-normal"
          style={{ color: "var(--muted-text)" }}
          data-testid="session-states-window-label"
          title="Counts reflect runs started in the last 24 hours. Expand an agent row to see every run under that agent."
        >
          last 24 hours
        </span>
      </div>
      <div className="px-3 pb-3">
        <SessionStateBar flavors={flavors} counts={sessionStateCounts} />
      </div>

      {/* Flavors */}
      <div className="px-3 pb-2 pt-2 text-xs font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--text-secondary)" }}>
        Agents
        {activeFlavorFilter && (
          <span className="ml-1 font-normal" style={{ color: "var(--primary)" }}>
            (filtered)
          </span>
        )}
      </div>
      {/* Scrollable flavor list. Caps at ~6 rows (240px) so a long
          flavor list never pushes POLICY EVENTS / DIRECTIVE ACTIVITY /
          CONTEXT off-screen below. The fade gradient at the bottom is
          a soft visual cue that there is more to scroll to -- only
          rendered when the row count actually overflows the viewport.

          flexShrink: 0 + minHeight: 80 is load-bearing: the parent
          FleetPanel is a `flex flex-col overflow-y-auto` with a
          bounded viewport height, and flex children default to
          `flex-shrink: 1`. Without these two props the flavor list
          collapses to its min-content (~1 row) whenever total
          sidebar content exceeds the viewport, because the flex
          algorithm shrinks children BEFORE the parent's overflow-y
          kicks in. Pinning `flex: "0 0 auto"` via shrink-0 keeps the
          list at its natural size (capped by maxHeight), and the
          minHeight floor guarantees at least two rows are visible
          even in the degenerate case where flex-shrink would
          otherwise win. */}
      <div
        className="thin-scrollbar pb-3"
        style={{
          overflowY: "auto",
          minHeight: 80,
          maxHeight: 240,
          flexShrink: 0,
          position: "relative",
          scrollbarWidth: "thin",
        }}
      >
        {flavors.map((f) => (
          <ErrorBoundary
            key={f.flavor}
            resetKey={f.flavor}
            fallback={(error) => <ErrorNotice kind="row" className="flex-wrap px-3 py-2" {...error} />}
          >
            <FlavorItem
              flavor={f}
              isActive={activeFlavorFilter === f.flavor}
              onFlavorClick={onFlavorClick}
              directives={directivesForAgent(f, customDirectivesByFlavor)}
              sidebarWidth={sidebarWidth}
            />
          </ErrorBoundary>
        ))}
        {flavors.length > 6 && (
          <div
            data-testid="flavor-list-fade"
            style={{
              position: "absolute",
              bottom: 0,
              left: 0,
              right: 0,
              height: 24,
              background:
                "linear-gradient(to bottom, transparent, var(--surface))",
              pointerEvents: "none",
            }}
          />
        )}
      </div>

      {/* Policy Events -- header + body are BOTH hidden when there's
          no recent enforcement activity. Mirrors DIRECTIVE ACTIVITY
          below: the sidebar only carries operational sections that
          have something to show. Each row reads
            getEventDetail(evt)               (top line, font-mono)
            flavor · trunc(session_id) · BADGE (bottom line)
          where BADGE is WARN / BLOCK / DEGRADE in the eventBadgeConfig
          badge text shade (textVar) of the hue shared with the swimlane
          badge, Investigate POLICY facet, and drawer detail row -- one
          colour family across every surface; the dot takes the hue. */}
      {policyEvents.length > 0 && (
        <>
          <div
            className="px-3 pb-2 pt-2 text-xs font-semibold uppercase tracking-[0.06em]"
            style={{ color: "var(--text-secondary)" }}
            data-testid="policy-events-header"
          >
            Policy Events
          </div>
          <div className="px-3 pb-3">
            <div className="space-y-0.5">
              {policyEvents.map((fe, i) => {
                const evt = fe.event;
                const badge = eventBadgeConfig[evt.event_type];
                const dotColor = badge?.cssVar ?? "var(--event-warn)";
                const topLine = getEventDetail(evt);
                return (
                  <div
                    key={`${fe.arrivedAt}-${i}`}
                    className="flex items-center gap-2"
                    style={{ height: 32 }}
                    data-testid={`policy-event-row-${evt.event_type}`}
                  >
                    <span
                      className="inline-block rounded-full"
                      style={{
                        width: 8,
                        height: 8,
                        background: dotColor,
                        flexShrink: 0,
                      }}
                    />
                    <div className="flex-1 min-w-0">
                      <TruncatedText
                        as="div"
                        className="font-mono text-xs"
                        style={{ color: "var(--text)" }}
                        text={topLine}
                      />
                      <div
                        className="text-[11px] truncate"
                        style={{ color: "var(--muted-text)" }}
                        title={`${evt.flavor} · ${truncateSessionId(evt.session_id)}${badge ? ` · ${badge.label}` : ""}`}
                      >
                        {evt.flavor} · {truncateSessionId(evt.session_id)}
                        {badge && (
                          <>
                            {" · "}
                            <span
                              className="font-semibold"
                              style={{ color: badge.textVar, fontSize: 10 }}
                            >
                              {badge.label}
                            </span>
                          </>
                        )}
                      </div>
                    </div>
                    <span
                      className="font-mono text-[11px] shrink-0"
                      style={{ color: "var(--muted-text)" }}
                    >
                      {new Date(fe.arrivedAt).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                        second: "2-digit",
                      })}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        </>
      )}

      {/* Directive Activity -- header + body are BOTH hidden when
          there's no activity. The section only appears when there's
          something operational to show, per the cleanup request. */}
      {directiveEvents.length > 0 && (
        <>
          <div
            className="px-3 pb-2 pt-2 text-xs font-semibold uppercase tracking-[0.06em]"
            style={{ color: "var(--text-secondary)" }}
            data-testid="directive-activity-header"
          >
            Directive Activity
          </div>
          <div className="px-3 pb-3">
            <div className="space-y-0.5">
              {directiveEvents.map((fe, i) => {
              const evt = fe.event;
              const payload = evt.payload;
              const status = payload?.directive_status;
              const dotColor = getDirectiveResultColor(evt.event_type, status);

              // Top line: directive name (preferred) or directive_action,
              // falling back to a generic label so the row never reads
              // as a bare event_type.
              const topLine =
                evt.event_type === "directive_result"
                  ? payload?.directive_name ?? payload?.directive_action ?? "directive result"
                  : payload?.directive_action ?? evt.event_type;

              const badge = getDirectiveBadge(payload);

              return (
                <div
                  key={`${fe.arrivedAt}-${i}`}
                  className="flex items-center gap-2"
                  style={{ height: 32 }}
                >
                  <span
                    className="inline-block rounded-full"
                    style={{
                      width: 8,
                      height: 8,
                      background: dotColor,
                      flexShrink: 0,
                    }}
                  />
                  <div className="flex-1 min-w-0">
                    <TruncatedText
                      as="div"
                      className="font-mono text-xs"
                      style={{ color: "var(--text)" }}
                      text={topLine}
                    />
                    <div
                      // Mixed inline content with a colored badge span;
                      // native ``title`` surfaces the composed string
                      // on hover even when the ellipsis isn't actually
                      // rendered. Cheaper than splitting the badge out.
                      className="text-[11px] truncate"
                      style={{ color: "var(--muted-text)" }}
                      title={`${evt.flavor} · ${truncateSessionId(evt.session_id)}${badge ? ` · ${badge.label}` : ""}`}
                    >
                      {evt.flavor} · {truncateSessionId(evt.session_id)}
                      {badge && (
                        <>
                          {" · "}
                          <span
                            className="font-semibold"
                            style={{ color: badge.color, fontSize: 10 }}
                          >
                            {badge.label}
                          </span>
                        </>
                      )}
                    </div>
                  </div>
                  <span
                    className="font-mono text-[11px] shrink-0"
                    style={{ color: "var(--muted-text)" }}
                  >
                    {new Date(fe.arrivedAt).toLocaleTimeString([], {
                      hour: "2-digit",
                      minute: "2-digit",
                      second: "2-digit",
                    })}
                  </span>
                </div>
              );
            })}
            </div>
          </div>
        </>
      )}

      {/* Context facets sidebar. Only renders when at least one
          facet has 2+ distinct values -- single-value facets aren't
          useful as filters. */}
      <ContextFacetSection
        facets={contextFacets}
        filters={contextFilters}
        onToggle={onContextFilter}
        onClear={onClearContext}
      />

      {children}

      {/* Drag handle for resizing the sidebar. Pattern mirrors
          Timeline.tsx's left-panel resize handle: 6px hit area,
          absolute-positioned against the sticky flex column, accent
          on hover. Width persists on mouseup only (see
          handleResizeStart onUp above). */}
      <div
        data-testid="fleet-sidebar-resize-handle"
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize fleet sidebar"
        style={{
          position: "absolute",
          right: 0,
          top: 0,
          bottom: 0,
          width: 6,
          cursor: "col-resize",
          zIndex: 10,
          background: "transparent",
          transition: "background 0.1s",
        }}
        onMouseEnter={(e) => {
          e.currentTarget.style.background = "var(--accent)";
        }}
        onMouseLeave={(e) => {
          e.currentTarget.style.background = "transparent";
        }}
        // Pointer events for cross-browser drag (Firefox).
        // See handleResizeStart docstring.
        onPointerDown={handleResizeStart}
        onTouchStart={(e) => e.preventDefault()}
      />
    </div>
  );
}

/**
 * Curated CONTEXT whitelist for the Fleet sidebar. The server
 * counts nine runtime-context keys; arch, git_branch, python_version
 * and process_name are left out here. The Investigate
 * page exports a broader CONTEXT_FACET_KEYS covering its own
 * richer filter model; the sidebar's five keys are intentionally
 * narrower because it's a glanceable fleet-level view, not a
 * drilled-in session query surface. Kept inline rather than
 * imported because the two lists serve different pages.
 */
const FLEET_SIDEBAR_CONTEXT_KEYS = [
  "os",
  "hostname",
  "user",
  "git_repo",
  "orchestration",
] as const;

/**
 * CONTEXT sidebar section. Renders every curated whitelist key that
 * the backend returned with at least one value. Single-value curated
 * keys still render -- they are informational today and become
 * clickable filters the moment a second value lands in the fleet. A
 * ``length >= 2`` gate would hide the whole section on a one-host /
 * one-user fleet, where the sidebar still has to show at a glance
 * which axes exist.
 */
function ContextFacetSection({
  facets,
  filters,
  onToggle,
  onClear,
}: {
  facets: ContextFacets;
  filters: ContextFilters;
  onToggle?: (key: string, value: string) => void;
  onClear?: () => void;
}) {
  // Curated whitelist in canonical order (identity first, then
  // runtime, then git / orchestration). Keys absent from the
  // response are skipped; keys with any values are rendered.
  const filterableKeys = FLEET_SIDEBAR_CONTEXT_KEYS.filter(
    (k) => (facets[k]?.length ?? 0) >= 1,
  );

  if (filterableKeys.length === 0) return null;

  const hasActiveFilters = Object.keys(filters).length > 0;

  return (
    <>
      <div
        className="flex items-center justify-between px-3 pb-2 pt-2 text-xs font-semibold uppercase tracking-[0.06em]"
        style={{ color: "var(--text-secondary)" }}
        data-testid="fleet-panel-context"
      >
        <span>Context</span>
        {hasActiveFilters && (
          <button
            type="button"
            onClick={onClear}
            className="flex h-4 w-4 items-center justify-center rounded-sm hover:bg-surface-hover"
            aria-label="Clear context filters"
            data-testid="context-clear"
          >
            <X size={12} style={{ color: "var(--text-muted)" }} />
          </button>
        )}
      </div>
      <div className="pb-3">
        {filterableKeys.map((key) => {
          const values = facets[key] ?? [];
          const selected = filters[key] ?? [];
          return (
            <div key={key} data-testid={`context-facet-${key}`}>
              <div
                className="flex items-center px-3"
                style={{
                  height: 28,
                  fontSize: 11,
                  fontWeight: 600,
                  color: "var(--text-secondary)",
                }}
              >
                {key}
              </div>
              {values.map((entry) => {
                const isSelected = selected.includes(entry.value);
                return (
                  <div
                    key={entry.value}
                    className="flex items-center gap-2 cursor-pointer hover:bg-surface-hover"
                    style={{
                      height: 24,
                      paddingLeft: 24,
                      paddingRight: 12,
                      // Subtle accent-glow tint on selected rows so
                      // the active filter state is obvious at a
                      // glance without needing to hunt for the
                      // filled dot.
                      background: isSelected
                        ? "var(--accent-glow)"
                        : undefined,
                    }}
                    onClick={() => onToggle?.(key, entry.value)}
                    data-testid={`context-value-${key}-${entry.value}`}
                  >
                    <span
                      className="inline-flex items-center justify-center shrink-0"
                      style={{ width: 12, height: 12 }}
                    >
                      <FacetIcon groupKey={key} value={entry.value} />
                    </span>
                    <TruncatedText
                      className="flex-1 font-mono"
                      style={{ fontSize: 12, color: "var(--text)" }}
                      text={entry.value}
                    />
                    <span
                      className="font-mono shrink-0"
                      style={{ fontSize: 11, color: "var(--muted-text)" }}
                    >
                      {entry.count}
                    </span>
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
    </>
  );
}

function SidebarRow({
  label,
  value,
  valueColor,
}: {
  label: string;
  value: string | number;
  valueColor?: string;
}) {
  return (
    <div className="flex items-center justify-between py-[5px] px-0 text-[13px]">
      {/* Labels on a single line so the "(1h)" suffix on the Tokens
          row never wraps. ``<TruncatedText/>`` surfaces the full
          label as a native ``title`` tooltip when the sidebar is
          dragged narrow enough to trigger truncation. */}
      <TruncatedText
        style={{ color: "var(--text-secondary)" }}
        text={label}
      />
      <span
        className="font-mono text-sm font-semibold"
        style={{ color: valueColor ?? "var(--text)" }}
      >
        {value}
      </span>
    </div>
  );
}

/** Width the agent name keeps on its line in a Fleet sidebar row
 *  before a pill wraps to the next line: about eight characters of
 *  the 12 px monospace label, enough to tell agents apart at the
 *  default 240 px sidebar width. */
const SIDEBAR_NAME_MIN_PX = 64;

/**
 * The custom directives registered under any flavor the agent's
 * sessions run as. A sidebar row is an agent (its ``flavor`` field
 * carries the agent_id), while a sensor registers its directives under
 * the flavor string its sessions carry, so the lookup goes through the
 * sessions' flavors; one agent can run under more than one.
 */
export function directivesForAgent(
  agent: FlavorSummary,
  byFlavor: ReadonlyMap<string, CustomDirective[]>,
): CustomDirective[] {
  const seen = new Set<string>();
  const out: CustomDirective[] = [];
  for (const flavor of new Set(agent.sessions.map((s) => s.flavor))) {
    for (const d of byFlavor.get(flavor) ?? []) {
      if (seen.has(d.id)) continue;
      seen.add(d.id);
      out.push(d);
    }
  }
  return out;
}

function FlavorItem({
  flavor,
  isActive,
  onFlavorClick,
  directives = [],
  sidebarWidth = FLEET_SIDEBAR_DEFAULT_WIDTH,
}: {
  flavor: FlavorSummary;
  isActive?: boolean;
  onFlavorClick?: (flavor: string) => void;
  /**
   * Custom directives registered under the flavors this agent's
   * sessions run as. When non-empty, a "Directives" button appears
   * alongside the optional "Stop All" button and opens a dialog with a
   * DirectiveCard per directive, each sending to this agent's live runs
   * (``agentId``) rather than to one session or the whole flavor.
   */
  directives?: CustomDirective[];
  /**
   * Live sidebar width (px). Only consulted to apply the defensive
   * FLEET_PILL_HIDE_MIN_WIDTH floor below which pills are suppressed
   * entirely. Gradual narrow-width degradation is handled by the
   * pill's own flex-shrink + ellipsis styling above. Optional so
   * existing tests that pre-date the resizable sidebar continue to
   * mount without supplying it.
   */
  sidebarWidth?: number;
}) {
  const [loading, setLoading] = useState(false);
  // Shown in place of the Stop All button after a stop is sent: how
  // many runs the API reached.
  const [sentMessage, setSentMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [directivesDialogOpen, setDirectivesDialogOpen] = useState(false);
  const markShuttingDown = useFleetStore((s) => s.markShuttingDown);

  // "Live" sessions = active OR idle. Idle agents are still
  // killable -- they'll receive the shutdown directive on their next
  // LLM call. Stop All was previously gated on `active_count > 0`
  // which hid the button for any flavor whose sessions had all
  // momentarily transitioned to idle, even though those sessions
  // are still very much alive. Mirrors SwimLane's `liveCount`
  // calculation so the FlavorItem and the swimlane row stay in
  // sync about what counts as "running".
  const liveSessions = flavor.sessions.filter(
    (s) => s.state === "active" || s.state === "idle",
  );
  const hasLive = liveSessions.length > 0;
  // Both controls address the agent by its id. A row a live update
  // built for a session with no agent_id (keyed by its flavor string)
  // has none, so it offers neither.
  const agentId = flavor.agent_id || null;
  // The name dialogs and labels use; ``flavor`` carries the agent_id.
  const agentLabel = flavor.agent_name ?? flavor.flavor;
  // Custom directives are offered only when a live session of the
  // agent runs custom handlers (the sensor): a directive sent from the
  // row reaches only live runs, an observer session (Claude Code over
  // OpenTelemetry) has no channel a directive could reach, and the
  // Claude Code plugin and the Agent SDK answer a custom one with an
  // error. See dashboard/src/lib/directives.ts.
  const hasDirectives =
    agentId !== null &&
    directives.length > 0 &&
    hasLiveCustomDirectiveSession(flavor.sessions);
  // Hide the Stop All button when every live session of this agent is
  // observer-only (Claude Code and every future hook-based plugin).
  // A mixed agent keeps the button because the stop still reaches
  // whichever sessions poll for directives.
  const canStopFlavor =
    agentId !== null && flavorHasDirectiveCapableSession(flavor.sessions);

  async function handleStopAll() {
    if (agentId === null) return;
    setLoading(true);
    setError(null);
    try {
      // One request for the agent: the API stops every live run of it
      // that can take a stop, including runs this page has not loaded
      // (it holds an agent's newest runs and the last day's page), and
      // never another agent's run that shares the flavor.
      const { count } = await createDirective({
        action: "shutdown",
        agent_id: agentId,
        reason: "manual_fleet_kill",
        grace_period_ms: SHUTDOWN_GRACE_PERIOD_MS,
      });
      // Mark the runs this page holds as shutting down so the
      // SessionDrawer (or any other per-session view) shows the
      // pulsing indicator immediately, before the WebSocket update
      // reflects the directive server-side.
      for (const s of stoppableSessions(flavor.sessions)) markShuttingDown(s.session_id);
      setSentMessage(count === null ? "Stop sent" : `Stop sent to ${runCountLabel(count)}`);
      setDialogOpen(false);
      setTimeout(() => setSentMessage(null), SUCCESS_MESSAGE_DISPLAY_MS);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setLoading(false);
    }
  }

  return (
    <div
      data-testid={`fleet-sidebar-agent-${flavor.agent_name ?? flavor.flavor}`}
      className="flex items-center justify-between cursor-pointer py-[5px] px-3 text-[13px] transition-colors hover:bg-surface-hover"
      style={
        isActive
          ? {
              borderLeft: "2px solid var(--accent)",
              background: "var(--accent-glow)",
              color: "var(--text)",
            }
          : { color: "var(--text)" }
      }
      onClick={(e) => {
        // The row's dialogs render in a portal, but React bubbles their
        // clicks (Stop All, Cancel, a directive's Run) through this row:
        // only a click on the row itself toggles the agent filter.
        if (!e.currentTarget.contains(e.target as Node)) return;
        onFlavorClick?.(flavor.flavor);
      }}
    >
      {/* The label group wraps instead of overflowing: pills keep
          their full width, so when the name, both pills and the count
          do not fit beside the action buttons, the trailing items move
          to a second line. Without the wrap the group overflowed under
          the action buttons and squeezed the name to zero width. */}
      <div
        data-testid="fleet-sidebar-agent-label"
        className="flex flex-wrap items-center gap-x-2 gap-y-1 min-w-0"
      >
        {/* ClaudeCode logo keys off ``client_type``
            (authoritative) with the legacy ``flavor === "claude-code"``
            string as a fallback for rows built before client_type
            propagated through the store. */}
        {(flavor.client_type === ClientType.ClaudeCode ||
          flavor.flavor === "claude-code") && (
          <ClaudeCodeLogo size={14} className="shrink-0" />
        )}
        {/* Label: prefer the human-readable agent_name over
            the agent_id-hijacked ``flavor`` field. Falls back to
            ``flavor`` only when agent_name is absent (legacy rows,
            WebSocket updates that land before the agents roster
            enriches the row). ``<TruncatedText/>`` auto-reveals the
            full value as a native tooltip on narrow sidebars. */}
        <TruncatedText
          className="font-mono text-xs"
          style={{
            // Line breaking uses the flex basis, so the name claims at
            // least SIDEBAR_NAME_MIN_PX of its line before a pill
            // wraps; it then grows up to its own width and truncates
            // with an ellipsis beyond that.
            flex: `1 1 ${SIDEBAR_NAME_MIN_PX}px`,
            minWidth: 0,
            maxWidth: "max-content",
          }}
          text={flavor.agent_name ?? flavor.flavor}
        />
        {/* Two sibling pills:
              - agent_type badge: Coding agent pill for coding, no pill
                for production (no badge for the default so production
                agents render cleanly).
              - client_type pill: Claude Code / Sensor, so the
                sidebar reads "what tool produced this" at a
                glance without hovering the icon.
            Both keep their full width and wrap to the next line when
            the row is too narrow; the name truncates instead. */}
        {sidebarWidth >= FLEET_PILL_HIDE_MIN_WIDTH &&
          flavor.agent_type === AgentType.Coding && (
            // Pills never truncate:
            // ``flex-shrink: 0`` so the sibling ``<TruncatedText/>``
            // agent_name is the shrink target instead.
            <CodingAgentBadge style={{ flexShrink: 0 }} />
          )}
        {sidebarWidth >= FLEET_PILL_HIDE_MIN_WIDTH && flavor.client_type && (
          <ClientTypePill
            clientType={flavor.client_type}
            size="compact"
            testId="flavor-client-type-pill"
          />
        )}
        {sidebarWidth >= FLEET_PILL_HIDE_MIN_WIDTH && (
          <TelemetrySourcePill
            telemetry={flavor.telemetry}
            clientType={flavor.client_type}
            testId="flavor-telemetry-source-pill"
          />
        )}
        <span className="text-[11px] font-mono" style={{ color: "var(--muted-text)" }}>
          ({flavor.active_count})
        </span>
        {isActive && (
          <button
            className="ml-1 flex h-4 w-4 items-center justify-center rounded-sm hover:bg-surface-hover"
            onClick={(e) => {
              e.stopPropagation();
              onFlavorClick?.(flavor.flavor);
            }}
            aria-label="Clear filter"
          >
            <X size={10} style={{ color: "var(--text-muted)" }} />
          </button>
        )}
      </div>
      {/* Action buttons -- icon-only so the flavor name doesn't
          truncate at the default 240px sidebar width. Both buttons
          carry a title attribute so the action is discoverable on
          hover and a data-testid for tests. */}
      <div
        data-testid="fleet-sidebar-agent-actions"
        className="flex items-center gap-1 shrink-0"
      >
      {hasDirectives && (
        <Dialog
          open={directivesDialogOpen}
          onOpenChange={setDirectivesDialogOpen}
        >
          <DialogTrigger asChild>
            <button
              data-testid={`flavor-directives-button-${flavor.flavor}`}
              title={`Trigger directives on ${agentLabel}`}
              aria-label={`Trigger directives on ${agentLabel}`}
              className="flex h-5 w-5 items-center justify-center rounded-sm transition-colors"
              style={{
                background: "var(--accent-glow)",
                color: "var(--accent)",
                border: "1px solid var(--accent-border)",
              }}
              onClick={(e) => e.stopPropagation()}
            >
              <Zap size={11} />
            </button>
          </DialogTrigger>
          <DialogContent>
            <DialogTitle>
              Trigger directives on {agentLabel}
            </DialogTitle>
            <p className="text-sm text-(--muted-text)">
              Each directive goes to every active or idle run of this
              agent under the flavor that registered it, including runs
              this page has not loaded. Parameters apply to all of them.
            </p>
            <div className="max-h-[60vh] overflow-y-auto pt-2">
              {directives.map((d) => (
                <DirectiveCard key={d.id} directive={d} agentId={agentId} />
              ))}
            </div>
            <div className="flex justify-end pt-2">
              <DialogClose asChild>
                <Button variant="ghost" size="sm">
                  Close
                </Button>
              </DialogClose>
            </div>
          </DialogContent>
        </Dialog>
      )}
      {hasLive && canStopFlavor && sentMessage === null && (
        <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
          <DialogTrigger asChild>
            <button
              data-testid={`flavor-stop-all-button-${flavor.flavor}`}
              title={`Stop all runs of ${agentLabel}`}
              aria-label={`Stop all runs of ${agentLabel}`}
              className="flex h-5 w-5 items-center justify-center rounded-sm transition-colors"
              style={{
                background: "rgba(239,68,68,0.15)",
                color: "var(--status-lost)",
                border: "1px solid rgba(239,68,68,0.3)",
              }}
              onClick={(e) => e.stopPropagation()}
            >
              <OctagonX size={11} />
            </button>
          </DialogTrigger>
          <DialogContent>
            <DialogTitle>
              Stop all runs of {agentLabel}?
            </DialogTitle>
            <p className="text-sm text-(--muted-text)">
              Every active or idle run of this agent that can take a stop
              will receive a shutdown directive, including runs this page
              has not loaded.
            </p>
            <div className="flex justify-end gap-2 pt-4">
              <DialogClose asChild>
                <Button variant="ghost" size="sm">
                  Cancel
                </Button>
              </DialogClose>
              <Button
                size="sm"
                className="bg-(--danger) text-white hover:bg-(--danger)/90"
                onClick={handleStopAll}
                disabled={loading}
              >
                {loading ? "Sending..." : "Stop All"}
              </Button>
            </div>
            {error && (
              <p
                role="alert"
                data-testid={`flavor-stop-all-error-${flavor.flavor}`}
                className="text-xs"
                style={{ color: "var(--danger)" }}
              >
                {error}
              </p>
            )}
          </DialogContent>
        </Dialog>
      )}
      {sentMessage !== null && (
        <span
          role="status"
          data-testid={`flavor-stop-all-sent-${flavor.flavor}`}
          className="text-[11px]"
          style={{ color: "var(--muted-text)" }}
        >
          {sentMessage}
        </span>
      )}
      </div>
    </div>
  );
}
