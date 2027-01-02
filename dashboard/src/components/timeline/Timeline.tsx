import React, { useLayoutEffect, useMemo, useState, useEffect, useCallback, useRef } from "react";
import { scaleTime } from "d3-scale";
import type { FlavorSummary } from "@/lib/types";
import {
  type TimeRange,
  TIMELINE_RANGE_MS,
  TIMELINE_WIDTH_PX,
  EVENT_CIRCLE_SIZE,
  LEFT_PANEL_MIN_WIDTH,
  LEFT_PANEL_MAX_WIDTH,
} from "@/lib/constants";
import {
  persistLeftPanelWidth,
  readPersistedLeftPanelWidth,
} from "@/lib/leftPanelWidth";
import {
  persistAllRowCollapsed,
  useAllRowCollapsed,
} from "@/lib/allRowCollapsed";
import { TimeAxis } from "./TimeAxis";
import { AllSwimLane } from "./SwimLane";
import { VirtualizedSwimLane } from "./VirtualizedSwimLane";
import { RunLanes } from "./RunLanes";
import { RUN_LANE_MAX_HEIGHT_PX, runLaneHeights } from "@/lib/run-lane-layout";
import type { LaneViewport } from "@/lib/lane-viewport";
import type { RunLink } from "@/lib/run-link";
import { isKeyboardFocus } from "@/lib/keyboard-focus";
import {
  SubAgentConnector,
  centreWithin,
  circleCentre,
  pickSpawnEvent,
  type SubAgentConnectorSpec,
} from "./SubAgentConnector";
import { bucketFor, groupChildrenUnderParents } from "@/lib/fleet-ordering";
import { deriveRelationship, scrollToAgentRow } from "@/lib/relationship";
import { eventsCache } from "@/hooks/useSessionEvents";
import { ErrorBoundary, ErrorNotice } from "@/components/ui/error-boundary";

/**
 * Space between the label strip (where the AgentStatusBadge sits) and
 * the oldest circle, and between the newest circle and the panel's
 * right edge: enough that a circle at either end of the window never
 * reads as touching the badge or the edge.
 */
const TIMELINE_EDGE_BUFFER_PX = 8;

/**
 * How far the time scale is inset from each end of the timeline
 * panel: half a circle plus the buffer. A circle is centred on its
 * time, so a circle at the window's start clears the label strip by
 * the buffer, and one at "now" sits whole inside the panel, where the
 * panel's ``overflow: hidden`` would otherwise clip its right half. The
 * ▶ of a run that has just started (1 px plus a 10 px glyph right of
 * its start) fits in the same inset. The rows, the grid overlay and
 * the time axis share the scale, so a circle, its grid line and its
 * label sit at one x.
 */
export const TIMELINE_SCALE_INSET_PX = TIMELINE_EDGE_BUFFER_PX + EVENT_CIRCLE_SIZE / 2;

/**
 * The run (session id) a swimlane mark belongs to: event circles and
 * run glyphs carry ``data-session-id``. Null for anything else, such
 * as row chrome, the axis or empty panel space.
 */
function runIdOf(target: EventTarget | null): string | null {
  if (!(target instanceof Element)) return null;
  return target.closest("[data-session-id]")?.getAttribute("data-session-id") ?? null;
}


interface TimelineProps {
  flavors: FlavorSummary[];
  flavorFilter?: string | null;
  timeRange: TimeRange;
  onNodeClick: (sessionId: string, eventId?: string, event?: import("@/lib/types").AgentEvent) => void;
  activeFilter?: string | null;
  paused?: boolean;
  pausedAt?: Date | null;
  /**
   * "Effective now" in ms-epoch form, owned by Fleet. When provided,
   * it replaces the local `now` tick + rAF fallback below -- Fleet's
   * single source of truth drives the scale domain's right edge, the
   * live feed cutoff, and the token counter in lockstep. Optional so
   * existing unit tests that mount <Timeline> directly without Fleet
   * keep working via the wall-clock fallback.
   */
  effectiveNowMs?: number;
  sessionVersions?: Record<string, number>;
  /**
   * Set of session IDs that match the active CONTEXT sidebar filter.
   * null = no filters active, every session matches. Sessions not in
   * the set are hidden inside SwimLane, AND any flavor whose sessions
   * have zero overlap with this set is dropped entirely from the
   * timeline -- see filteredFlavors below for the flavor-level cull.
   */
  matchingSessionIds?: Set<string> | null;
  /**
   * Agents whose row draws as run lanes (``RunLanes``): one lane per
   * run in the window. The per-agent swimlane modal names its agent;
   * the Fleet view names none and keeps every row compact.
   */
  expandedAgentIds?: ReadonlySet<string>;
  /**
   * The client height of the scroll viewport the Timeline sits in (the
   * per-agent modal's). With ``expandedAgentIds``, the lanes share what
   * the rest of the Timeline leaves of it (``runLaneHeights``).
   */
  viewportHeight?: number;
  /**
   * The same viewport's width and horizontal scroll, which the run lanes
   * read themselves (the headings span the width; marker text keeps to
   * the visible part of each panel), so a sideways scroll re-renders the
   * lanes and not the Timeline.
   */
  laneViewport?: LaneViewport;
  /**
   * Called with the first run-lane group's lane count and the height of
   * the rest of the content (less the other groups), whenever either
   * changes: the modal gives its Live feed's height up to those lanes
   * when they do not fit (``feedHeightCap``).
   */
  onRunLaneSpace?: (space: RunLaneSpace) => void;
  /**
   * The per-agent modal's run link, which the run lanes light from and
   * set on hover (see ``lib/run-link.ts``).
   */
  runLink?: RunLink;
  /** The run the modal's Live feed is filtered to: its lane's label is
   *  pressed. */
  runFilter?: string | null;
  /** A lane label's click: the modal filters its feed to that run, or
   *  clears the filter when it is the filtered run. */
  onRunFilter?: (sessionId: string) => void;
  /** Opens the per-agent swimlane modal; a row with two or more runs at
   *  once then shows the runs chip (see SwimLane). */
  onExpandRuns?: (agentId: string) => void;
}

/** Data attribute on each run lane, which the lane sizing counts. */
const RUN_LANE_ROW_SELECTOR = "[data-run-lane-row]";

/** A group of run lanes: an agent's heading and its lanes. */
const RUN_LANE_GROUP_SELECTOR = '[data-run-lanes="true"]';

/** The first run-lane group (the modal's own agent): its lane count, and
 *  the height of everything else the Timeline draws (axis, ALL row, the
 *  group's heading and border) less the other groups, which scroll; the
 *  viewport's height does not change it. */
export interface RunLaneSpace {
  laneCount: number;
  restPx: number;
  /** The run-lane groups drawn: the first and its sub-agents'. */
  groupCount: number;
}

export function Timeline({
  flavors,
  flavorFilter,
  timeRange,
  onNodeClick,
  activeFilter,
  paused,
  pausedAt,
  effectiveNowMs,
  sessionVersions,
  matchingSessionIds = null,
  expandedAgentIds,
  viewportHeight,
  laneViewport,
  onRunLaneSpace,
  onExpandRuns,
  runLink,
  runFilter = null,
  onRunFilter,
}: TimelineProps) {
  // Resizable left panel width. Persisted to localStorage so the
  // user's preference survives page reloads. Clamped on init AND on
  // every drag so a stale storage value can't push the panel past
  // its bounds.
  const [leftPanelWidth, setLeftPanelWidth] = useState<number>(
    readPersistedLeftPanelWidth,
  );

  // Mirror leftPanelWidth into a ref so handleResizeStart can read
  // the latest value at drag-start time WITHOUT taking leftPanelWidth
  // as a useCallback dependency. The previous design had
  // leftPanelWidth in deps -- which meant the callback identity
  // changed on every drag frame, causing React to rebind the
  // onMouseDown handler on every move. The ref approach removes the
  // dep churn entirely; the in-progress drag still uses the
  // closed-over startWidth so behavior is unchanged.
  const leftPanelWidthRef = useRef(leftPanelWidth);
  useEffect(() => {
    leftPanelWidthRef.current = leftPanelWidth;
  }, [leftPanelWidth]);

  // Fleet-wide ALL aggregate row collapse state. Persisted via
  // ``persistAllRowCollapsed`` to a dedicated localStorage key so
  // the preference survives reloads independent of the left-panel
  // width. Default is collapsed (true) — the AllSwimLane renders a
  // 24px toggle bar that the operator can chevron-expand on
  // demand. ``useAllRowCollapsed`` subscribes to the same-tab
  // CustomEvent so a future second consumer would stay in sync
  // without prop drilling.
  const allRowCollapsed = useAllRowCollapsed();
  const handleAllRowToggle = useCallback(() => {
    persistAllRowCollapsed(!allRowCollapsed);
  }, [allRowCollapsed]);

  const handleResizeStart = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      // Pointer Events rather than mouse events. Firefox aborts a
      // global ``mousemove`` drag the moment its text-selection
      // heuristic kicks in over any text-bearing ancestor (the
      // swimlane's flavor labels / agent names) —
      // ``e.preventDefault()`` on mousedown isn't sufficient because
      // Firefox restarts the selection on the first ``mousemove`` it
      // gets to itself. Pointer events sit in a separate event class
      // that bypasses text-selection heuristics in every modern
      // browser. Same fix applied in
      // ``components/fleet/FleetPanel.tsx`` and
      // ``pages/Investigate.tsx``.
      e.preventDefault();
      const startX = e.clientX;
      const startWidth = leftPanelWidthRef.current;

      const onMove = (ev: PointerEvent) => {
        const delta = ev.clientX - startX;
        const next = Math.min(
          LEFT_PANEL_MAX_WIDTH,
          Math.max(LEFT_PANEL_MIN_WIDTH, startWidth + delta),
        );
        setLeftPanelWidth(next);
        // persistLeftPanelWidth writes localStorage AND fires a same-
        // tab CustomEvent so Fleet.tsx's left-fade overlay tracks the
        // column's right edge as the user drags.
        persistLeftPanelWidth(next);
      };

      const onUp = () => {
        document.removeEventListener("pointermove", onMove);
        document.removeEventListener("pointerup", onUp);
        document.removeEventListener("pointercancel", onUp);
      };

      document.addEventListener("pointermove", onMove);
      document.addEventListener("pointerup", onUp);
      document.addEventListener("pointercancel", onUp);
    },
    [],
  );

  // Live-updating "now" — throttled to 10fps (100ms) for performance.
  // The tick is kept alive as long as there is at least one event
  // circle inside the current [scaleStart, scaleEnd] domain across
  // any session in the fleet; see hasVisibleEventsInWindow below.
  // The previous implementation gated this on liveSessionCount
  // (number of active/idle/stale sessions), which froze the clock
  // whenever every session was closed/lost -- even while closed-
  // session circles were still visible. Those frozen circles then
  // failed to scroll out of the time window because the time window
  // itself stopped advancing. Keying off visible events instead
  // makes the clock track whatever is actually being drawn.
  const [now, setNow] = useState(() => new Date());

  // scaleEndMs / rangeMs are derived below from `now`; forward-
  // declare them at their final values so the visibility memo can
  // depend on them. They are declared inside useMemo below too, but
  // we need their primitive ms form for this dependency list. See
  // rawEndMs / scaleEndMs computation a few lines down.
  const rangeMs = TIMELINE_RANGE_MS[timeRange] ?? 60_000;
  // Prefer Fleet's effectiveNowMs (pause / catch-up / live all
  // collapse into a single ms-epoch there). Fall back to the local
  // paused/pausedAt/now chain for standalone test mounts.
  const rawEndMs =
    effectiveNowMs !== undefined
      ? effectiveNowMs
      : paused && pausedAt
        ? pausedAt.getTime()
        : now.getTime();
  const scaleEndMs = Math.floor(rawEndMs / 1000) * 1000;

  // True when any session in the fleet has at least one cached event
  // whose occurred_at lands inside the current [scaleStart, scaleEnd]
  // domain. Drives:
  //   1. the rAF tick's stop condition (visible circles must keep
  //      scrolling with the time window), and
  //   2. the AllSwimLane visibility gate passed below (the ALL row
  //      should hide only when the window is completely empty, not
  //      when all sessions happen to be closed).
  //
  // Reads straight from the module-level eventsCache populated by
  // useSessionEvents -- no new API calls, no new state. sessionVersions
  // is a dep so WebSocket-injected events force a recompute.
  const hasVisibleEventsInWindow = useMemo(() => {
    const startMs = scaleEndMs - rangeMs;
    // Upper bound uses `t >= startMs` only, not a hard `t <= scaleEndMs`.
    // scaleEndMs is floored to 1-second granularity (see comment further
    // down), so an event whose occurred_at lands in the current (partial)
    // second would otherwise fail the check and the ALL row would flicker
    // off between the floor boundary and the next tick. A just-arrived
    // WebSocket event with t slightly past scaleEndMs also counts here,
    // which is what lets the rAF restart when new activity arrives after
    // the timeline has gone idle.
    for (const f of flavors) {
      for (const s of f.sessions) {
        const cached = eventsCache.get(s.session_id);
        if (!cached) continue;
        for (const e of cached) {
          const t = new Date(e.occurred_at).getTime();
          if (t >= startMs) return true;
        }
      }
    }
    return false;
    // Lint suppression rationale: ``sessionVersions`` is the
    // membership-change signal; flavors[].sessions[].events identity
    // changes via the same per-session version bump, so deps are
    // funnelled through ``sessionVersions`` rather than the deep
    // event arrays. Adding the deep ``events`` would be either
    // wrong (no membership change → no re-fire) or redundant
    // (covered by versions). ``startMs`` derives from
    // ``scaleEndMs`` and ``rangeMs`` already in deps.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [flavors, sessionVersions, scaleEndMs, rangeMs]);

  useEffect(() => {
    if (paused) return;
    // Fleet drives re-renders via effectiveNowMs; the local rAF is
    // a no-op in that path. Unit tests that mount Timeline directly
    // still hit the fallback below.
    if (effectiveNowMs !== undefined) return;
    if (!hasVisibleEventsInWindow) {
      // Nothing to animate right now. Snap `now` to the wall clock
      // once so scaleEnd catches up -- this is what lets a fresh
      // WebSocket event (which bumps sessionVersions → re-renders →
      // hasVisibleEventsInWindow recomputes with the snapped
      // scaleEnd) flip the flag back to true and restart the rAF.
      // Without this snap, scaleEnd would stay frozen at the value
      // it held when rAF last stopped, and a new event arriving at
      // wall-clock would sit just outside [scaleStart, scaleEnd]
      // forever. Done on the next frame rather than synchronously in
      // the effect, which would render twice in a row.
      const snap = requestAnimationFrame(() => setNow(new Date()));
      return () => cancelAnimationFrame(snap);
    }
    let rafId: number;
    let lastUpdate = 0;
    const tick = (timestamp: number) => {
      if (timestamp - lastUpdate >= 100) {
        setNow(new Date());
        lastUpdate = timestamp;
      }
      rafId = requestAnimationFrame(tick);
    };
    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [paused, hasVisibleEventsInWindow, effectiveNowMs]);

  const filteredFlavors = useMemo(() => {
    let result = flavors;
    if (flavorFilter) {
      result = result.filter((f) => f.flavor === flavorFilter);
    }
    // FIX 3 -- when a CONTEXT filter is active, drop any flavor whose
    // sessions have zero overlap with matchingSessionIds. The flavor
    // header used to render anyway and the user saw a label with no
    // body underneath. Hiding the whole flavor row keeps the swimlane
    // dense and matches the filter status bar count.
    if (matchingSessionIds !== null) {
      result = result.filter((f) =>
        f.sessions.some((s) => matchingSessionIds.has(s.session_id)),
      );
    }
    // β-grouping: group child flavors immediately under their parent
    // flavor in the visible list. ``deriveRelationship`` resolves
    // each flavor's ``parentAgentId`` against the visible fleet;
    // ``groupChildrenUnderParents`` reorders so each child sits
    // right after its parent. Within a parent group, children sort
    // by their earliest session's ``started_at`` ASC (spawn-time
    // order). Lone flavors and parents whose parent isn't visible
    // keep their natural activity-bucket position from the upstream
    // sort owned by Fleet's store.
    const earliestStartedAt = (f: typeof result[number]): string => {
      let earliest: string | undefined;
      for (const s of f.sessions) {
        if (!earliest || s.started_at < earliest) earliest = s.started_at;
      }
      return earliest ?? "";
    };
    const parentByFlavor = new Map<string, string | null>();
    for (const f of result) {
      const rel = deriveRelationship(f.flavor, f.sessions, result);
      parentByFlavor.set(
        f.flavor,
        rel.mode === "child" ? rel.parentAgentId : null,
      );
    }
    return groupChildrenUnderParents(result, {
      id: (f) => f.flavor,
      parentId: (f) => parentByFlavor.get(f.flavor) ?? null,
      childOrder: (f) => earliestStartedAt(f),
    });
  }, [flavors, flavorFilter, matchingSessionIds]);

  // Topology lookup keyed by flavor. Built once per
  // filteredFlavors change so the per-row prop lookup stays O(1)
  // at render time. ``"child"`` rows light up the
  // ``[data-topology="child"]`` indent + bg-tint via globals.css.
  //
  // The gate is a pure ``rel.mode === "child"`` check against the
  // session-linkage scan: any row whose relationship pill reads
  // "↳ child of {parent}" semantically IS a child, regardless of
  // whether its parent agent currently lives in the visible
  // window. The row's own pill stays accurate either way, so the
  // indent + tint must match the pill. SubAgentConnector.tsx
  // separately gates connector rendering on both endpoints being
  // visible — the two concerns decouple cleanly.
  const topologyByFlavor = useMemo(() => {
    const m = new Map<string, "root" | "child">();
    for (const f of filteredFlavors) {
      const rel = deriveRelationship(f.flavor, f.sessions, filteredFlavors);
      m.set(f.flavor, rel.mode === "child" ? "child" : "root");
    }
    return m;
  }, [filteredFlavors]);

  // Floor the scale's right-hand domain to 1-second granularity.
  // The rAF loop above still ticks `now` every 100ms so derived
  // visuals (hover tooltips, transient layout) stay smooth, but
  // feeding a stable primitive (ms epoch floored to 1s) into the
  // scale memo keeps its identity stable for a full second. Before
  // this floor, scale churned 10x/sec, which in turn invalidated
  // every per-session `nodes` memo at the same cadence and defeated
  // the SwimLane.memo custom equality that bails out for sub-second
  // domain deltas. Events only arrive at human speed -- a 1-second
  // step on the time axis is imperceptible.
  // rangeMs / rawEndMs / scaleEndMs are declared above because
  // hasVisibleEventsInWindow depends on them; scaleEnd (Date object)
  // stays here next to its consumers.
  const scaleEnd = useMemo(() => new Date(scaleEndMs), [scaleEndMs]);
  const start = useMemo(() => new Date(scaleEndMs - rangeMs), [scaleEndMs, rangeMs]);

  // Fixed canvas width for every range. The xScale maps the range
  // domain to the canvas less TIMELINE_SCALE_INSET_PX at each end --
  // wider time ranges produce denser circles, which is the correct
  // trade-off. No horizontal scrollbar appears.
  const timelineWidth = TIMELINE_WIDTH_PX;

  const scale = useMemo(
    () =>
      scaleTime()
        .domain([start, scaleEnd])
        .range([TIMELINE_SCALE_INSET_PX, timelineWidth - TIMELINE_SCALE_INSET_PX]),
    [start, scaleEnd, timelineWidth]
  );

  // X positions for the 6 vertical grid lines that drop down from
  // the time axis labels through every flavor row. Same fractions
  // as the labels in TimeAxis.tsx (0, 0.2, 0.4, 0.6, 0.8, 1.0). The
  // i=5 entry sits at xScale(now) and is highlighted as the "now"
  // line.
  const gridLines = useMemo(() => {
    return Array.from({ length: 6 }, (_, i) => {
      const fraction = i / 5;
      const msAgo = Math.round(rangeMs * (1 - fraction));
      return scale(new Date(scaleEndMs - msAgo));
    });
  }, [scale, rangeMs, scaleEndMs]);

  // Sub-agent time-flow connector overlay. Hooks declared BEFORE
  // the empty-fleet early return below per the rules-of-hooks
  // contract; the useLayoutEffect's body short-circuits cleanly
  // when there's nothing to measure.
  const innerContentRef = useRef<HTMLDivElement | null>(null);

  // Run-lane sizing (the per-agent modal). Every lane gets an equal
  // share of what the rest of the content leaves of the viewport. The
  // rest is measured from the rendered content less the lanes, so the
  // time axis, the ALL row in either state, the lane headings and any
  // compact sub-agent rows all count without the Timeline knowing their
  // heights. Measured after every render, and again whenever the content
  // resizes: a lane opening or closing as a run enters or leaves the
  // window can land without re-rendering the Timeline.
  const hasRunLanes = expandedAgentIds !== undefined && expandedAgentIds.size > 0;
  const [runLaneHeight, setRunLaneHeight] = useState(RUN_LANE_MAX_HEIGHT_PX);
  const fillHeight = viewportHeight;
  const reportedSpace = useRef<RunLaneSpace | null>(null);
  const measureRunLanes = useCallback(() => {
    const content = innerContentRef.current;
    if (!content || fillHeight === undefined) return;
    const lanes = content.querySelectorAll<HTMLElement>(RUN_LANE_ROW_SELECTOR);
    let lanesPx = 0;
    for (const lane of lanes) lanesPx += lane.offsetHeight;
    const restPx = content.offsetHeight - lanesPx;
    // The first group's lanes, which the modal's feed gives up height
    // for; the other groups (sub-agents') below them scroll, so they
    // count in neither.
    const groups = Array.from(content.querySelectorAll<HTMLElement>(RUN_LANE_GROUP_SELECTOR));
    const leadLanes = groups[0]?.querySelectorAll<HTMLElement>(RUN_LANE_ROW_SELECTOR) ?? [];
    let leadRestPx = content.offsetHeight;
    for (const lane of leadLanes) leadRestPx -= lane.offsetHeight;
    for (const group of groups.slice(1)) leadRestPx -= group.offsetHeight;
    const prev = reportedSpace.current;
    if (
      !prev ||
      prev.laneCount !== leadLanes.length ||
      prev.restPx !== leadRestPx ||
      prev.groupCount !== groups.length
    ) {
      reportedSpace.current = { laneCount: leadLanes.length, restPx: leadRestPx, groupCount: groups.length };
      onRunLaneSpace?.(reportedSpace.current);
    }
    if (lanes.length === 0) return;
    const next = runLaneHeights(lanes.length, fillHeight - restPx).laneHeight;
    setRunLaneHeight((height) => (height === next ? height : next));
  }, [fillHeight, onRunLaneSpace]);
  useLayoutEffect(() => {
    if (hasRunLanes) measureRunLanes();
  });
  useEffect(() => {
    if (!hasRunLanes || typeof ResizeObserver === "undefined") return;
    const content = innerContentRef.current;
    if (!content) return;
    const observer = new ResizeObserver(() => measureRunLanes());
    observer.observe(content);
    return () => observer.disconnect();
  }, [hasRunLanes, measureRunLanes]);

  const [connectorSpecs, setConnectorSpecs] = useState<
    SubAgentConnectorSpec[]
  >([]);
  const [overlaySize, setOverlaySize] = useState<{
    width: number;
    height: number;
  }>({ width: 0, height: 0 });

  // The run whose mark (event circle or run glyph) is under the
  // pointer, and the run whose glyph has keyboard focus. Either lights
  // that run's connectors (the pointer wins while both are set). One
  // delegated handler on the content root reads the mark's
  // ``data-session-id``, rather than a callback threaded through every
  // memoised row and circle.
  const [pointerRunId, setPointerRunId] = useState<string | null>(null);
  const [focusRunId, setFocusRunId] = useState<string | null>(null);
  const handleMarkPointerOver = useCallback((e: React.MouseEvent) => {
    setPointerRunId(runIdOf(e.target));
  }, []);
  const handleMarkPointerLeave = useCallback(() => {
    setPointerRunId(null);
  }, []);
  const handleMarkFocus = useCallback((e: React.FocusEvent) => {
    setFocusRunId(isKeyboardFocus(e.target) ? runIdOf(e.target) : null);
  }, []);
  const handleMarkBlur = useCallback(() => {
    setFocusRunId(null);
  }, []);
  const hoveredRunId = pointerRunId ?? focusRunId;
  // Connector specs depend on ``eventsCache`` which is a module-
  // level Map populated asynchronously by ``useSessionEvents``
  // per-session fetches. The cache mutation does NOT trigger a
  // Timeline re-render (the per-session hooks bump their own
  // local state, not Timeline's), so the layout effect would
  // freeze on its empty-cache snapshot. Bumping a nonce on a
  // short interval forces the effect to re-fire until specs
  // are stable. The interval clears itself once specs are
  // non-empty AND a maximum back-off elapses to keep the
  // overhead bounded on long-lived dashboards.
  const [connectorNonce, setConnectorNonce] = useState(0);
  useEffect(() => {
    // Bump every 1s for the lifetime of the page. The cost is one
    // useLayoutEffect re-run per second per Timeline mount, which
    // is dwarfed by the rAF cadence the rest of the timeline
    // already drives. Keeping the bump always-on rather than time-
    // boxing covers slow-fetch scenarios where the test runner
    // takes > 10s to settle a page (parallel-worker contention,
    // cold-cache reload), which surfaced as flaky T34 runs.
    const id = window.setInterval(() => {
      setConnectorNonce((n) => n + 1);
    }, 1000);
    return () => window.clearInterval(id);
  }, []);
  useLayoutEffect(() => {
    const container = innerContentRef.current;
    if (!container) return;
    const containerRect = container.getBoundingClientRect();
    setOverlaySize({
      width: containerRect.width,
      height: containerRect.height,
    });
    // session_id → row element via the SwimLane row's
    // data-agent-id attribute. The connector geometry must anchor
    // on a LIVE row (one carrying the actual event circles), not a
    // VirtualizedSwimLane placeholder spacer; the placeholder also
    // carries data-agent-id so scrollToAgentRow can still find it
    // for click-pill-to-jump, but we filter it out here via
    // ``:not([data-virtualized])`` so a connector line never
    // anchors to an empty spacer rectangle.
    const sessionToRow = new Map<string, HTMLElement>();
    for (const f of filteredFlavors) {
      const row = container.querySelector<HTMLElement>(
        `[data-agent-id="${CSS.escape(f.flavor)}"]:not([data-virtualized])`,
      );
      if (!row) continue;
      for (const s of f.sessions) {
        sessionToRow.set(s.session_id, row);
      }
    }
    const specs: SubAgentConnectorSpec[] = [];
    const seen = new Set<string>();
    const domain = scale.domain();
    const [domainStartDate, domainEndDate] = [domain[0], domain[1]];
    if (!domainStartDate || !domainEndDate) return;
    const domainStart = domainStartDate.getTime();
    const domainEnd = domainEndDate.getTime();
    for (const childFlavor of filteredFlavors) {
      for (const childSession of childFlavor.sessions) {
        const parentId = childSession.parent_session_id;
        if (!parentId) continue;
        const parentRow = sessionToRow.get(parentId);
        const childRow = sessionToRow.get(childSession.session_id);
        // Both rows must currently be MOUNTED (not virtualized as a
        // spacer). VirtualizedSwimLane's spacer carries no
        // data-agent-id, so the lookup naturally returns undefined
        // for evicted rows and the connector skips them.
        if (!parentRow || !childRow) continue;
        if (parentRow === childRow) continue;
        const parentEvents = eventsCache.get(parentId);
        const childEvents = eventsCache.get(childSession.session_id);
        if (!parentEvents?.length || !childEvents?.length) continue;
        // Pick the child's first event INSIDE the visible domain
        // rather than the absolute first event. A long-running
        // child session whose ``session_start`` is at an old
        // timestamp (e.g. seeded at -2h relative to NOW) but
        // which has fresh tool_call events from the keep-alive
        // watchdog at NOW-30s would otherwise pick the old
        // session_start as ``childEvents[0]``, fail the domain
        // check below, and skip the connector — even though the
        // child has visible event circles inside the window.
        // Anchoring on the first in-domain event matches the
        // visible swimlane state.
        const childFirstEvent = childEvents.find((e) => {
          const t = new Date(e.occurred_at).getTime();
          return t >= domainStart && t <= domainEnd;
        });
        if (!childFirstEvent) continue;
        const parentSpawnEvent = pickSpawnEvent(parentEvents, childFirstEvent);
        if (!parentSpawnEvent) continue;
        const parentTs = new Date(parentSpawnEvent.occurred_at).getTime();
        // The parent's spawn event must ALSO be in domain. The
        // child anchor above is already in domain by construction.
        if (parentTs < domainStart || parentTs > domainEnd) {
          continue;
        }
        // Measure the two circles rather than recomputing where they
        // should be: whatever offsets the rows apply (the panel
        // inset, the centre line, a circle's size), the path then
        // starts and ends on what is drawn. The lookup is scoped to
        // each row because the expanded ALL row renders the same
        // event ids. A circle that is not mounted skips the pair;
        // the 1 s nonce re-runs this effect.
        const parentCircle = parentRow.querySelector<HTMLElement>(
          `[data-event-id="${CSS.escape(parentSpawnEvent.id)}"]`,
        );
        const childCircle = childRow.querySelector<HTMLElement>(
          `[data-event-id="${CSS.escape(childFirstEvent.id)}"]`,
        );
        if (!parentCircle || !childCircle) continue;
        const parentBox = parentCircle.getBoundingClientRect();
        const childBox = childCircle.getBoundingClientRect();
        // A circle within the panel's inset of "now" is clipped by its
        // row's timeline panel; a connector to its centre would run
        // past the now line. Skip the pair, as for an unmounted circle.
        // The panel is the circle's own: a row drawn as run lanes has
        // one per lane.
        const parentPanel = parentCircle.closest(
          '[data-testid="swimlane-timeline-panel"]',
        );
        const childPanel = childCircle.closest(
          '[data-testid="swimlane-timeline-panel"]',
        );
        if (
          !parentPanel ||
          !childPanel ||
          !centreWithin(parentBox, parentPanel.getBoundingClientRect()) ||
          !centreWithin(childBox, childPanel.getBoundingClientRect())
        ) {
          continue;
        }
        const parentCentre = circleCentre(parentBox, containerRect);
        const childCentre = circleCentre(childBox, containerRect);
        const id = `${parentId}->${childSession.session_id}`;
        if (seen.has(id)) continue;
        seen.add(id);
        specs.push({
          id,
          parentSessionId: parentId,
          childSessionId: childSession.session_id,
          parentEventId: parentSpawnEvent.id,
          childEventId: childFirstEvent.id,
          parentX: parentCentre.x,
          parentY: parentCentre.y,
          // ``offsetWidth`` ignores transforms, so a hovered
          // (scaled) circle still yields its resting radius.
          parentR: parentCircle.offsetWidth / 2,
          childX: childCentre.x,
          childY: childCentre.y,
        });
      }
    }
    setConnectorSpecs(specs);
    // ``leftPanelWidth`` is not read above, but a drag moves every
    // circle, so it re-runs the measurement.
  }, [
    filteredFlavors,
    scale,
    leftPanelWidth,
    sessionVersions,
    connectorNonce,
  ]);

  // "Now" in a lane panel's coordinates: marker text never runs past it.
  const nowX = timelineWidth - TIMELINE_SCALE_INSET_PX;

  // Bucket-divider rows interleaved with VirtualizedSwimLane rows.
  // Walks ``filteredFlavors`` once, tracking the previous ROOT
  // flavor's bucket so a thin horizontal divider is injected at
  // LIVE→RECENT and RECENT→IDLE transitions between parent-child
  // clusters (no label, just a visual gap). Bucket-for reads
  // ``last_seen_at`` against ``rawEndMs`` so it picks up the rAF
  // pause / catch-up time source Fleet drives.
  //
  // Children (topology="child") are SKIPPED for divider calculation
  // and don't advance ``prevBucket``: a parent and its sub-agents
  // share one visual group regardless of each row's individual
  // bucket. Without this skip the loop would inject a divider
  // between a LIVE parent and its RECENT-bucket child (closed
  // sub-agent), splitting the cluster mid-group. The divider key
  // is also pinned to the flavor it precedes so duplicate
  // (prev → next) bucket transitions across the list don't collide
  // on a shared `bucket-live-to-recent` key — that collision was
  // the root of the "dividers accumulate" visual artifact reported
  // on PR #33.
  //
  // Declared above the conditional `flavors.length === 0` early
  // return so the hook order stays stable on every render
  // (rules-of-hooks). The empty-fleet branch never references
  // ``swimlaneRows`` so the wasted memo is purely cosmetic.
  const swimlaneRows = useMemo(() => {
    let prevBucket: "live" | "recent" | "idle" | null = null;
    const rendered: React.ReactNode[] = [];
    for (const f of filteredFlavors) {
      const isChild = topologyByFlavor.get(f.flavor) === "child";
      const b = bucketFor(f.last_seen_at, rawEndMs);
      if (!isChild && prevBucket !== null && b !== prevBucket) {
        rendered.push(
          <div
            key={`bucket-divider-before-${f.flavor}`}
            data-testid={`bucket-divider-${prevBucket}-${b}`}
            aria-hidden="true"
            style={{
              height: 1,
              background: "var(--border)",
              margin: "4px 0",
            }}
          />,
        );
      }
      if (expandedAgentIds?.has(f.flavor)) {
        // Drawn as run lanes, and never virtualized: the lane sizing
        // counts the lanes in the DOM, and the modal holds few rows.
        rendered.push(
          <SwimlaneRowBoundary key={f.flavor} flavor={f.flavor}>
            <RunLanes
              flavor={f.flavor}
              agentName={f.agent_name}
              clientType={f.client_type ?? undefined}
              telemetry={f.telemetry ?? undefined}
              agentType={f.agent_type}
              sessions={f.sessions}
              scale={scale}
              onSessionClick={onNodeClick}
              timelineWidth={timelineWidth}
              leftPanelWidth={leftPanelWidth}
              activeFilter={activeFilter}
              sessionVersions={sessionVersions}
              matchingSessionIds={matchingSessionIds}
              topology={topologyByFlavor.get(f.flavor) ?? "root"}
              onScrollToAgent={scrollToAgentRow}
              laneHeight={runLaneHeight}
              laneViewport={laneViewport}
              nowX={nowX}
              runLink={runLink}
              runFilter={runFilter}
              onRunFilter={onRunFilter}
            />
          </SwimlaneRowBoundary>,
        );
        if (!isChild) prevBucket = b;
        continue;
      }
      rendered.push(
        <SwimlaneRowBoundary key={f.flavor} flavor={f.flavor}>
          <VirtualizedSwimLane
            flavor={f.flavor}
            agentName={f.agent_name}
            clientType={f.client_type ?? undefined}
            telemetry={f.telemetry ?? undefined}
            agentType={f.agent_type}
            sessions={f.sessions}
            scale={scale}
            onSessionClick={onNodeClick}
            timelineWidth={timelineWidth}
            leftPanelWidth={leftPanelWidth}
            activeFilter={activeFilter}
            sessionVersions={sessionVersions}
            matchingSessionIds={matchingSessionIds}
            topology={topologyByFlavor.get(f.flavor) ?? "root"}
            onExpandRuns={onExpandRuns}
            // Clicking the relationship pill jumps to another agent's
            // swimlane row by its agent_id (see
            // lib/relationship.ts::scrollToAgentRow for the shared
            // rationale on the intentional querySelector bypass of React
            // refs). One stable function, so a Timeline render does not
            // re-render every row for a new handler.
            onScrollToAgent={scrollToAgentRow}
          />
        </SwimlaneRowBoundary>,
      );
      // Only update prevBucket on root rows. Children inherit their
      // parent's cluster scope; advancing prevBucket on a child
      // would compare the next root row against the child's bucket,
      // producing a spurious divider between the cluster end and
      // the next root.
      if (!isChild) {
        prevBucket = b;
      }
    }
    return rendered;
  }, [
    filteredFlavors,
    topologyByFlavor,
    rawEndMs,
    onNodeClick,
    scale,
    timelineWidth,
    leftPanelWidth,
    activeFilter,
    sessionVersions,
    matchingSessionIds,
    expandedAgentIds,
    runLaneHeight,
    laneViewport,
    nowX,
    onExpandRuns,
    runLink,
    runFilter,
    onRunFilter,
  ]);

  if (flavors.length === 0) {
    return (
      <div className="flex h-64 items-center justify-center text-(--muted-text)">
        No agents connected. Start an agent with flightdeck_sensor.init() to
        see it here.
      </div>
    );
  }

  // Total content width = leftPanelWidth + TIMELINE_WIDTH_PX. The
  // timeline area is fixed at 900px; only the left panel resizes.
  // No horizontal scrollbar — the entire row fits in the visible
  // area at every range.
  const innerWidth = timelineWidth + leftPanelWidth;

  return (
    <div
      className="relative"
      // overflow-y: clip (NOT hidden) does not establish a scroll
      // container, which lets the time axis row use position:
      // sticky; top: 0 against Fleet.tsx's outer vertical scroller.
      // overflow-x: visible was overflow-x: hidden pre-S-SWIM; the
      // hidden value clipped Timeline's content at its parent's
      // clientWidth, which meant Fleet's S-SWIM horizontal scroll
      // container saw no overflow even when innerWidth (leftPanel +
      // 900px timeline) exceeded the viewport. visible lets content
      // extend into Fleet's scroll context where the user can pan
      // to it; the timeline's natural right edge is still at
      // innerWidth so nothing renders beyond it.
      style={{ overflowX: "visible", overflowY: "clip" }}
      data-testid="timeline-scroll"
    >
      <div
        ref={innerContentRef}
        style={{ width: innerWidth, minWidth: "100%", position: "relative" }}
        onMouseOver={handleMarkPointerOver}
        onMouseLeave={handleMarkPointerLeave}
        onFocus={handleMarkFocus}
        onBlur={handleMarkBlur}
      >
        {/* Sub-agent connector overlay. z-index 2 like the event
            circles, but first in the DOM, so the circles paint over
            the connector ends without either being hidden. The
            overlay's pointerEvents are limited to the path stroke so
            swimlane row clicks pass through empty connector space.
            ``hoveredId`` lights the connectors of the run whose mark
            is hovered or focused. */}
        <SubAgentConnector
          connectors={connectorSpecs}
          width={overlaySize.width}
          height={overlaySize.height}
          hoveredId={hoveredRunId}
        />
        {/* Vertical grid line overlay. Six lines at the same x
            positions as the time axis labels, dropping from the top
            of the inner content div to the bottom of the last
            flavor row. Constrained to the right-panel area only
            (left: leftPanelWidth, width: timelineWidth) so the
            resizable label column stays clean. zIndex: 1 so lines
            paint ABOVE the flavor row backgrounds but BELOW the
            event circles (which use zIndex 2). pointerEvents: none
            keeps it from blocking circle clicks. */}
        <div
          style={{
            position: "absolute",
            top: 0,
            bottom: 0,
            left: leftPanelWidth,
            width: timelineWidth,
            pointerEvents: "none",
            zIndex: 1,
          }}
          data-testid="timeline-grid-overlay"
        >
          {gridLines.map((x, i) => {
            const isNow = i === 5;
            return (
              <div
                key={i}
                data-testid={isNow ? "grid-line-now" : `grid-line-${i}`}
                style={{
                  position: "absolute",
                  left: x,
                  top: 0,
                  bottom: 0,
                  width: 1,
                  // var(--border) (medium brightness, between
                  // --border-subtle and --border-strong) gives the
                  // non-now lines enough contrast to be visible
                  // through the row backgrounds without competing
                  // with event circles. var(--border-default) does
                  // not exist in the theme.
                  background: isNow
                    ? "var(--accent)"
                    : "var(--border)",
                  opacity: isNow ? 0.6 : 0.4,
                }}
              />
            );
          })}
        </div>

        {/* Full-height drag handle for resizing the left panel. Lives
            here, as a sibling of the grid overlay, rather than inside
            the 28-px sticky time-axis spacer above -- that placement
            clipped the grab area to a thin strip next to the top
            pills, which was too small to be discoverable or reliable.
            Sticky at `left: leftPanelWidth - 5` so the 10-px-wide
            transparent hit-area straddles the label column's right
            border (the column edge stays at `leftPanelWidth`; the
            transparent strip just gives the operator a generous
            grab target around it). Sticky, as the label column is:
            where the swimlane is wider than its view it scrolls
            sideways under the column, and a handle placed in the
            content would move away from the edge with it. The track
            spans the content, so the handle has the room to stick at
            every scroll position, and takes no pointer events itself.
            zIndex 10 sits above the sticky time axis (z 4) and the
            grid overlay (z 1) so the user can still grab it while
            hovering a pill or a grid line. The 6-px earlier hit area
            was hard to land on; 10 px matches what feels right
            alongside the visible 1-px column border. */}
        <div style={{ position: "absolute", inset: 0, zIndex: 10, pointerEvents: "none" }}>
          <div
            data-testid="left-panel-resize-handle"
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize left panel"
            style={{
              position: "sticky",
              left: leftPanelWidth - 5,
              width: 10,
              height: "100%",
              pointerEvents: "auto",
              cursor: "col-resize",
              background: "transparent",
              transition: "background 0.1s",
            }}
            onMouseEnter={(e) => {
              e.currentTarget.style.background = "var(--accent)";
            }}
            onMouseLeave={(e) => {
              e.currentTarget.style.background = "transparent";
            }}
            // Pointer events (not mouse) so Firefox does not abort the
            // drag the moment its text-selection heuristic fires over a
            // label-bearing ancestor — see handleResizeStart docstring.
            onPointerDown={handleResizeStart}
            // ``touch-action: none`` opts the handle out of the
            // browser's default touch panning so a finger drag also
            // resizes instead of scrolling the page.
            onTouchStart={(e) => e.preventDefault()}
          />
        </div>

        {/* Shared time axis. Sticky on the vertical axis so it stays
            pinned at the top of the right panel as flavor rows scroll
            past. The container's parent (Fleet.tsx) provides vertical
            scroll; this sticky positions against that scroll context. */}
        <div
          className="flex"
          // The modal's cues for lanes out of view count from below it.
          data-timeline-axis="true"
          style={{
            position: "sticky",
            top: 0,
            zIndex: 4,
            background: "var(--bg)",
          }}
        >
          {/* Left spacer above the flavor labels column. Sticky
              horizontally so it stays pinned over the labels when
              the user scrolls right. Width tracks the resizable
              leftPanelWidth. The resize handle that used to live
              inside this 28-px spacer is now rendered as a sibling
              of the grid-lines overlay (outside the sticky time-
              axis row) so its height spans the full swimlane --
              see the comment on the handle div below. */}
          <div
            className="shrink-0"
            // The modal's "more above" cue sits in this empty cell.
            data-timeline-axis-label="true"
            style={{
              width: leftPanelWidth,
              height: 28,
              position: "sticky",
              left: 0,
              zIndex: 5,
              background: "var(--bg)",
              borderRight: "1px solid var(--border)",
            }}
          />
          <div style={{ width: timelineWidth, flexShrink: 0 }}>
            <TimeAxis
              scale={scale}
              timeRange={timeRange}
              paused={paused}
            />
          </div>
        </div>

        {/* ALL aggregate row.
            Sits above the FLAVORS section as a single collapsible
            lane that merges every session's events into one
            timeline. Default state is collapsed (toggle bar only):
            once the `/agents` page exists as the dedicated
            fleet-overview surface, the ALL row's pulse is
            redundant for most operators. The chevron toggle
            expands the row; the preference is persisted to
            localStorage via `persistAllRowCollapsed` so the
            choice survives reloads. When expanded, the lane
            reads from the unfiltered `flavors` prop (NOT
            `filteredFlavors`) so it always shows the whole
            fleet regardless of the CONTEXT sidebar filter --
            it's a fleet-wide overview, not a filtered subset.
            The event-type filter (`activeFilter`) still applies
            inside each circle via EventNode.isVisible. */}
        <AllSwimLane
          flavors={flavors}
          scale={scale}
          onSessionClick={onNodeClick}
          timelineWidth={timelineWidth}
          leftPanelWidth={leftPanelWidth}
          activeFilter={activeFilter}
          sessionVersions={sessionVersions}
          collapsed={allRowCollapsed}
          onToggle={handleAllRowToggle}
        />

        {/* FLAVORS section header.
            Flex row with the label slot sticky to the viewport's
            left edge. The drag handle for resizing the left panel
            lives on the time axis row's sticky spacer above (which
            is vertically sticky so the handle stays visible even
            when the user scrolls through many flavors). */}
        <div
          style={{
            display: "flex",
            alignItems: "center",
            height: 24,
            borderBottom: "1px solid var(--border-subtle)",
            background: "var(--bg)",
            width: innerWidth,
          }}
        >
          <div
            style={{
              width: leftPanelWidth,
              flexShrink: 0,
              position: "sticky",
              left: 0,
              zIndex: 3,
              background: "var(--bg)",
              display: "flex",
              alignItems: "center",
              height: "100%",
              paddingLeft: 12,
            }}
          >
            <span
              style={{
                fontSize: 10,
                fontWeight: 700,
                letterSpacing: "0.08em",
                color: "var(--muted-text)",
                textTransform: "uppercase",
                fontFamily: "var(--font-ui)",
              }}
            >
              Agents
              {matchingSessionIds !== null && (
                <span
                  data-testid="flavors-filtered-suffix"
                  style={{
                    marginLeft: 6,
                    fontWeight: 400,
                    textTransform: "none",
                    letterSpacing: 0,
                    color: "var(--accent)",
                  }}
                >
                  (filtered)
                </span>
              )}
            </span>
          </div>
          <div style={{ width: timelineWidth, flexShrink: 0 }} />
        </div>

        {/* Flavor rows. Wrapped in VirtualizedSwimLane so rows
            scrolled out of the Fleet panel unmount to a same-height
            spacer. At 50+ flavors a smoke test fleet was exceeding
            9,000 DOM nodes and 80 ms of style-recalc per tick --
            memoization alone couldn't fix that because the absolute
            DOM footprint was the bottleneck. Per-row state is
            entirely derived from the agent's session list so the
            unmount round-trip is lossless. The ALL row above is NOT
            virtualized -- it's always the top row and would defeat
            its own purpose if it flickered between spacer and real
            content. */}
        {swimlaneRows}
      </div>
    </div>
  );
}

/** One agent's row, or its group of run lanes: a run that cannot be drawn
 *  costs its agent's row. The notice keeps to the visible left edge as the
 *  label strip does, and the row's agent id, which a click on a
 *  relationship pill scrolls to. */
function SwimlaneRowBoundary({ flavor, children }: { flavor: string; children: React.ReactNode }) {
  return (
    <ErrorBoundary
      resetKey={flavor}
      fallback={(error) => (
        <div data-agent-id={flavor} className="flex h-12 items-center border-b border-border-subtle bg-surface">
          <ErrorNotice kind="row" className="sticky left-0 px-3" {...error} />
        </div>
      )}
    >
      {children}
    </ErrorBoundary>
  );
}
