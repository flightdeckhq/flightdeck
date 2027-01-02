import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { X } from "lucide-react";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Timeline, type RunLaneSpace } from "@/components/timeline/Timeline";
import { SWIMLANE_LABEL_BACKDROP_VAR } from "@/components/timeline/SwimLane";
import { TopologyCell } from "@/components/fleet/TopologyCell";
import { AgentStatusBadge } from "@/components/timeline/AgentStatusBadge";
import { EventDetailDrawer } from "@/components/fleet/EventDetailDrawer";
import { LiveFeed } from "@/components/fleet/LiveFeed";
import { SessionDrawer } from "@/components/session/SessionDrawer";
import { useAgentSummary } from "@/hooks/useAgentSummary";
import { useNow } from "@/hooks/useNow";
import { eventsCache, fullHistoryLoaded, mergeIntoEventsCache, mergeSessionEvents } from "@/hooks/useSessionEvents";
import { useEventsCacheEpoch } from "@/lib/events-cache-epoch";
import { useFleetStore } from "@/store/fleet";
import { fetchSession } from "@/lib/api";
import { LANE_FOLD_FOOTER_HEIGHT_PX, feedHeightCap, foldFooterFor } from "@/lib/run-lane-layout";
import { createLaneViewport } from "@/lib/lane-viewport";
import { createRunLink } from "@/lib/run-link";
import { truncateSessionId } from "@/lib/events";
import {
  formatLatencyMs,
  formatTokens,
} from "@/lib/agents-format";
import { AgentCost } from "./AgentCost";
import { LaneFoldCues } from "./LaneFoldCues";
import type { AgentEvent, AgentSummary, FeedEvent } from "@/lib/types";
import {
  DEFAULT_TIME_RANGE,
  FEED_MAX_EVENTS,
  TIME_RANGE_OPTIONS,
  TIMELINE_RANGE_MS,
  type TimeRange,
} from "@/lib/constants";

/** Stable empty feed, so a closed modal's feed keeps its identity. */
const EMPTY_FEED: FeedEvent[] = [];

/** How often the Live feed strip's time window advances. The
 *  narrowest picker range is one minute, so a five-second step keeps
 *  the strip's oldest edge within a twelfth of the window of the
 *  swimlane's, without re-rendering the modal (and its Timeline)
 *  every second. */
const FEED_WINDOW_TICK_MS = 5_000;

/**
 * How many runs' histories the modal fetches at once as it opens: a
 * browser opens at most six connections to one origin over HTTP/1.1, so
 * more would only queue inside it, and holding two back leaves the page's
 * other requests (the KPI summary, the run drawer) a connection.
 */
export const SEED_FETCH_CONCURRENCY = 4;

/** Scroll the swim viewport to its right edge, where the "now" pole
 *  sits. */
function snapToNow(el: HTMLDivElement): void {
  el.scrollLeft = el.scrollWidth - el.clientWidth;
}

/**
 * Which agent a page's per-agent modal is open on, by id, looked up in
 * ``agents`` (the roster). When the agent leaves the roster (a reload, a
 * filter), the modal closes for good: the id is cleared, so the modal
 * never reopens by itself when the agent comes back.
 */
export function usePerAgentModalTarget(agents: readonly AgentSummary[]): {
  agent: AgentSummary | null;
  open: (agentId: string) => void;
  close: () => void;
} {
  const [agentId, setAgentId] = useState<string | null>(null);
  const agent = useMemo(
    () => (agentId ? (agents.find((a) => a.agent_id === agentId) ?? null) : null),
    [agents, agentId],
  );
  // Adjusted during render, as the modal's own reset is.
  if (agentId !== null && agent === null) setAgentId(null);
  const close = useCallback(() => setAgentId(null), []);
  return { agent, open: setAgentId, close };
}

interface PerAgentSwimlaneModalProps {
  /** The agent whose swimlane is being viewed. ``null`` keeps the
   *  modal mounted-but-hidden so close animations can play out. */
  agent: AgentSummary | null;
  onClose: () => void;
}

export function PerAgentSwimlaneModal({
  agent,
  onClose,
}: PerAgentSwimlaneModalProps) {
  const [timeRange, setTimeRange] = useState<TimeRange>(DEFAULT_TIME_RANGE);
  // Show-sub-agents toggle. Default ON for parents (the relationship
  // is the primary reason an operator opens the modal on a parent);
  // DISABLED + off for lone agents (no sub-agents to render).
  // Lazy useState initialiser reads ``agent?.topology`` once on
  // mount so the first paint already shows the right scoping —
  // a bare ``useState(false)`` + post-mount effect would briefly
  // flash the lone-scoped lanes on slower connections. The
  // ``useEffect`` below still resets the toggle whenever the
  // modal re-points at a different agent.
  const [showSubAgents, setShowSubAgents] = useState(
    () => agent?.topology === "parent",
  );
  const [selectedEvent, setSelectedEvent] = useState<AgentEvent | null>(null);
  // The run open in the run drawer, from a run glyph click or the event
  // drawer's "View entire run".
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  // The run the Live feed is filtered to, from a lane label's click.
  const [runFilter, setRunFilter] = useState<string | null>(null);

  // Reset the toggle and the window to the shared default whenever the
  // modal re-points at a different agent — a reopen never inherits the
  // prior agent's range, event or run. Adjusted during render, keyed on
  // the agent.
  const pointedAt = `${agent?.agent_id ?? ""}|${agent?.topology ?? ""}`;
  const [resetFor, setResetFor] = useState(pointedAt);
  if (pointedAt !== resetFor) {
    setResetFor(pointedAt);
    setShowSubAgents(agent?.topology === "parent");
    setTimeRange(DEFAULT_TIME_RANGE);
    setSelectedEvent(null);
    setSelectedRunId(null);
    setRunFilter(null);
  }

  const { summary } = useAgentSummary(agent?.agent_id ?? "", {
    period: "7d",
    bucket: "day",
  });
  const totals = summary?.totals;

  const allFlavors = useFleetStore((s) => s.flavors);

  // Filter the swimlane's flavors to the focused agent + its
  // sub-agents (when the toggle is on). Lone agents always
  // render a single row regardless of toggle state.
  const scopedFlavors = useMemo(() => {
    if (!agent) return [];
    const subAgentParentIds = new Set<string>();
    // A flavor is a sub-agent of the focused agent when any of
    // its sessions carries a parent_session_id pointing at a
    // session belonging to the focused agent. The fleet store's
    // flavors[].sessions[] carry this linkage directly so the
    // walk is one pass over the in-memory roster.
    const focusedFlavor = allFlavors.find(
      (f) => f.flavor === agent.agent_id,
    );
    if (focusedFlavor) {
      for (const s of focusedFlavor.sessions) {
        subAgentParentIds.add(s.session_id);
      }
    }
    return allFlavors.filter((f) => {
      if (f.flavor === agent.agent_id) return true;
      if (!showSubAgents) return false;
      return f.sessions.some(
        (s) =>
          s.parent_session_id !== null &&
          s.parent_session_id !== undefined &&
          subAgentParentIds.has(s.parent_session_id),
      );
    });
  }, [agent, allFlavors, showSubAgents]);

  // Modal-scoped live feed pipeline. Reads from the SAME source
  // the swimlane uses (``eventsCache``, populated by
  // ``useSessionEvents`` per-session fetches) so the feed always
  // matches what the lanes show.
  //
  //   1. On mount + scope change: per-session ``fetchSession``
  //      for each scoped session_id. Skips sessions whose whole
  //      history ``eventsCache`` holds (``fullHistoryLoaded``),
  //      unless the live stream reconnected since;
  //      populates the cache on fetch resolve
  //      so the swimlane's ``useSessionEvents`` reads find it
  //      pre-warmed. Seeds the feed from the union of cached
  //      events across the scoped session set.
  //   2. On every batch of live events: ``useFleetStore.lastEvents``
  //      changes. Those whose ``session_id`` is in scope are merged
  //      into ``eventsCache`` (mirrors Fleet.tsx's
  //      ``handleNewEvents`` so the swimlane sees them) and added
  //      to the feed state as ``FeedEvent``s.
  //
  // The match key is ``session_id``, not ``flavor`` — the fleet
  // store's ``flavors[].flavor`` carries the agent_id UUID
  // while ``AgentEvent.flavor`` still carries the
  // seed-time flavor string. ``session_id`` is stable on both
  // sides. The historical-bulk-events endpoint
  // (``GET /v1/events?from=…``) is intentionally NOT used here
  // — it returns events in a wall-clock time window which
  // diverges from what the swimlane shows for sessions whose
  // events are older than the picker's range.
  // Stable scope-key + Set. ``scopedFlavors`` reference flips
  // every time the fleet store mutates (which happens on every
  // WS event because the store rewrites its flavors array),
  // and a naive ``new Set(...)`` per render produces a fresh
  // Set reference each time. Feeding that into the seed
  // effect's dep array kept cancelling in-flight fetches
  // before they could settle. The sorted joined-key is the
  // structural identity of the scoped set; both the key and
  // the Set memo are stable across renders that don't change
  // the actual contents.
  const scopedSessionIdsKey = useMemo(() => {
    const ids: string[] = [];
    for (const f of scopedFlavors) {
      for (const s of f.sessions) ids.push(s.session_id);
    }
    return ids.sort().join(",");
  }, [scopedFlavors]);
  const scopedSessionIds = useMemo(
    () =>
      new Set(scopedSessionIdsKey ? scopedSessionIdsKey.split(",") : []),
    [scopedSessionIdsKey],
  );
  // A filter on a run that left the scope (Show sub-agents turned off
  // while a sub-agent's run was picked) is dropped. Adjusted during
  // render.
  if (runFilter !== null && !scopedSessionIds.has(runFilter)) setRunFilter(null);
  const lastEvents = useFleetStore((s) => s.lastEvents);
  const [feedState, setFeedEvents] = useState<FeedEvent[]>([]);
  // The agent whose seed the feed state holds. The feed is shown only
  // for that agent, so a reopened modal never shows the previous
  // agent's events while the new seed loads.
  const [feedAgentId, setFeedAgentId] = useState<string | undefined>(undefined);
  const arrivalCounter = useRef(0);
  const agentId = agent?.agent_id;
  // The live stream drops the events sent while it is down, so a run read
  // before it last reconnected may miss some: ``readAt`` holds the
  // ``resyncSeq`` this modal read each run at.
  const resyncSeq = useFleetStore((s) => s.resyncSeq);
  const readAt = useRef(new Map<string, number>());

  // Initial seed (and re-seed on scope change, and after the live
  // stream reconnected). Per-session
  // detail fetches resolve in parallel; events from already-
  // cached sessions read from ``eventsCache`` synchronously.
  // ``cancelled`` guard prevents a stale fetch from overwriting
  // a fresh-scope seed if the toggle flips mid-flight.
  // Deps key off the agent_id string and the scope key so the
  // effect doesn't re-run on every parent re-render.
  useEffect(() => {
    if (!agentId) return;
    // Aborted when the modal closes or the scope changes: requests in
    // flight are cancelled, not only their answers dropped.
    const controller = new AbortController();
    const sessionIds = scopedSessionIdsKey
      ? scopedSessionIdsKey.split(",")
      : [];
    // A run the cache holds whole is read from it. One it holds part of
    // (the Fleet page caches only its own window's events) is fetched,
    // or the modal's wider ranges would miss its older events, on its
    // lane and in the feed alike.
    const loadRun = async (sid: string) => {
      const cached = eventsCache.get(sid);
      const upToDate = (readAt.current.get(sid) ?? 0) === resyncSeq;
      if (cached && cached.length > 0 && fullHistoryLoaded.has(sid) && upToDate) return;
      try {
        const detail = await fetchSession(sid, undefined, controller.signal);
        if (controller.signal.aborted) return;
        // A fetch without a cap: the run's whole history. Merge, never
        // replace: a live tick may have reached the cache while the
        // fetch was in flight.
        fullHistoryLoaded.add(sid);
        readAt.current.set(sid, resyncSeq);
        mergeSessionEvents(sid, detail.events ?? []);
      } catch {
        // Aborted, or failed: the cache keeps what it has.
      }
    };
    // ``SEED_FETCH_CONCURRENCY`` workers take the runs in turn.
    let next = 0;
    const worker = async () => {
      while (next < sessionIds.length && !controller.signal.aborted) {
        const sid = sessionIds[next]!;
        next += 1;
        await loadRun(sid);
      }
    };
    Promise.all(
      Array.from({ length: Math.min(SEED_FETCH_CONCURRENCY, sessionIds.length) }, worker),
    )
      .then(() => {
        if (controller.signal.aborted) return;
        const all: FeedEvent[] = [];
        for (const sid of sessionIds) {
          for (const ev of eventsCache.get(sid) ?? []) {
            all.push({
              arrivedAt: new Date(ev.occurred_at).getTime(),
              event: ev,
            });
          }
        }
        // Newest first; LiveFeed has its own sort but pinning
        // the order here keeps the slice-cap aligned with what
        // the operator sees at the top.
        all.sort((a, b) => b.arrivedAt - a.arrivedAt);
        setFeedAgentId(agentId);
        setFeedEvents(all.slice(0, FEED_MAX_EVENTS));
      })
      // Each run's load catches its own errors, so this is for an
      // unexpected throw in the seed above: the next scope change
      // seeds again.
      .catch(() => {});
    return () => {
      controller.abort();
    };
  }, [agentId, scopedSessionIdsKey, resyncSeq]);

  // Live-tick accumulator. Dedup by ``event.id`` so a re-render
  // that re-fires the effect with the same events doesn't
  // double-append; ``arrivalCounter`` ref mirrors Fleet.tsx's
  // monotonic stamp so ``FeedEvent.arrivedAt`` stays unique
  // even when multiple WS events land in the same ms.
  // Also merges into ``eventsCache`` so the swimlane sees the
  // live tick alongside the feed (Fleet.tsx does the same in
  // its handleNewEvents path).
  useEffect(() => {
    if (!agentId) return;
    const scoped = lastEvents.filter((e) => scopedSessionIds.has(e.session_id));
    if (scoped.length === 0) return;
    mergeIntoEventsCache(scoped);
    const arrived: FeedEvent[] = scoped.map((event) => {
      arrivalCounter.current += 1;
      return { arrivedAt: Date.now() + arrivalCounter.current * 0.001, event };
    });
    setFeedEvents((prev) => {
      const held = new Set(prev.map((p) => p.event.id));
      const fresh = arrived.filter((fe) => !held.has(fe.event.id));
      // The newest first, as the seed leaves them.
      return fresh.length > 0 ? [...fresh.reverse(), ...prev].slice(0, FEED_MAX_EVENTS) : prev;
    });
  }, [agentId, lastEvents, scopedSessionIds]);

  // Picker-aware projection. ``feedEvents`` stays a strict
  // superset of what's visible — older events linger in memory
  // so widening the picker (e.g. 5m → 1h) re-exposes them
  // without a re-fetch. The Live feed strip below only sees the
  // subset whose ``occurred_at`` falls inside the current
  // picker window. The cutoff follows a clock that advances every
  // FEED_WINDOW_TICK_MS, so the window slides with time as the
  // swimlane lanes' scale domain does, and also recomputes on a
  // timeRange change or when live events arrive.
  const now = useNow(FEED_WINDOW_TICK_MS);
  const feedEvents = agentId && feedAgentId === agentId ? feedState : EMPTY_FEED;
  const visibleFeedEvents = useMemo(() => {
    const cutoffMs = now - TIMELINE_RANGE_MS[timeRange];
    return feedEvents.filter(
      (fe) =>
        new Date(fe.event.occurred_at).getTime() >= cutoffMs &&
        (runFilter === null || fe.event.session_id === runFilter),
    );
  }, [feedEvents, timeRange, now, runFilter]);

  // Modal swim viewport is narrower than the Timeline's natural
  // ``leftPanelWidth + TIMELINE_WIDTH_PX`` (≈1280 px) at the
  // 80 vw modal width — anything narrower than that produces a
  // horizontal scrollbar. The Fleet view sits in the page-width
  // viewport so the timeline fits and the "now" pole at the
  // rightmost pixel is visible at the right edge. In the modal,
  // ``scrollLeft = 0`` on first paint puts the user at the
  // OLDEST edge of the window — the now pole is rendered but
  // clipped past the visible scroll viewport. Snap to the
  // rightmost scroll position when the modal opens, when the
  // picker range changes, and when the scope flips, so the now
  // pole surfaces at the right edge of the visible swim
  // viewport in the same place Fleet shows it. Manual user
  // scrolling between these events is preserved.
  //
  // The scroll container lives in the dialog's portal, which can
  // mount in a later commit than the one that flips ``open``; a
  // ref read in that first commit is still null. The callback ref
  // snaps when the element attaches, and the layout effect snaps
  // again when the range or the scope changes.
  //
  // The same element is the viewport the run lanes size to: its height
  // is the space the lanes share (the window, the Live feed's height and
  // the header's wrap change it), kept in state; its width and horizontal
  // scroll decide which part of each lane shows, where marker text is
  // kept, and go to a store only the lanes read (``laneViewport``), so a
  // sideways scroll re-renders the lanes and not the modal. It is
  // observed for size, and its scroll read at most once a frame.
  const swimScrollRef = useRef<HTMLDivElement | null>(null);
  // The same element for the cues of lanes out of view, which read it
  // themselves.
  const [swimScrollEl, setSwimScrollEl] = useState<HTMLDivElement | null>(null);
  const [swimHeight, setSwimHeight] = useState<number | undefined>(undefined);
  const [laneViewport] = useState(createLaneViewport);
  const attachSwimScroll = useCallback((el: HTMLDivElement | null) => {
    swimScrollRef.current = el;
    setSwimScrollEl(el);
    if (!el) return;
    snapToNow(el);
    const readScroll = () => laneViewport.set({ width: el.clientWidth, scrollLeft: el.scrollLeft });
    const read = () => {
      setSwimHeight(el.clientHeight);
      readScroll();
    };
    read();
    let frame = 0;
    const onScroll = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        readScroll();
      });
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(read);
    observer?.observe(el);
    return () => {
      el.removeEventListener("scroll", onScroll);
      if (frame) cancelAnimationFrame(frame);
      observer?.disconnect();
      swimScrollRef.current = null;
      setSwimScrollEl(null);
    };
  }, [laneViewport]);

  // When the first group's lanes (the agent's own) at their minimum do
  // not fit above the Live feed, the feed gives up height to them, down
  // to its minimum, until three fit (``feedHeightCap``); the lanes, and
  // any sub-agent's group below them, scroll past that. The feed's body
  // and the scroll viewport (with the footer strip under it, while it
  // shows) are read from the page in one go, so their sum, which the
  // feed's height does not change, gives a cap that holds once the feed
  // takes it. The feed ignores the cap once the operator drags its resize
  // handle.
  const [laneSpace, setLaneSpace] = useState<RunLaneSpace | null>(null);
  const [feedCap, setFeedCap] = useState<number | undefined>(undefined);
  // The lanes overflow the lane area (``LaneFoldCues`` reads it), and the
  // footer strip under the viewport shows: its height belongs to the lane
  // area, so the feed's cap reads the viewport and the strip together.
  const [lanesOverflow, setLanesOverflow] = useState(false);
  const feedBodyRef = useRef<HTMLDivElement | null>(null);
  useLayoutEffect(() => {
    const scrollEl = swimScrollRef.current;
    const body = feedBodyRef.current;
    if (!laneSpace || !scrollEl || !body) return;
    const cap = feedHeightCap({
      laneCount: laneSpace.laneCount,
      laneSpacePx:
        scrollEl.clientHeight + (lanesOverflow ? LANE_FOLD_FOOTER_HEIGHT_PX : 0) - laneSpace.restPx,
      feedHeightPx: body.offsetHeight,
      // The lanes in view sit above the footer strip once the others
      // scroll past them.
      footerPx: foldFooterFor(laneSpace.laneCount, laneSpace.groupCount),
    });
    setFeedCap((prev) => (prev === cap ? prev : cap));
  }, [laneSpace, swimHeight, lanesOverflow]);
  const open = agent !== null;
  // An event circle opens the event drawer; a run glyph (no event) opens
  // the run drawer. One stable handler, so a modal render leaves the
  // swimlane's rows alone.
  const openMark = useCallback(
    (sessionId: string, _eventId?: string, event?: AgentEvent) => {
      if (event) setSelectedEvent(event);
      else setSelectedRunId(sessionId);
    },
    [],
  );
  // Every row in scope draws as run lanes, one per run: the agent's own
  // and, with Show sub-agents, each sub-agent's. Keyed by the ids, as
  // ``scopedFlavors`` is a new array on every fleet store write.
  const scopedAgentIdsKey = useMemo(
    () => scopedFlavors.map((f) => f.flavor).join(","),
    [scopedFlavors],
  );
  const expandedAgentIds = useMemo(
    () => new Set(scopedAgentIdsKey ? scopedAgentIdsKey.split(",") : []),
    [scopedAgentIdsKey],
  );
  // The run the pointer is on, lanes and feed alike (``lib/run-link.ts``):
  // read by each lane and feed row, so a hover re-renders neither the
  // modal nor the Timeline. Cleared when the modal closes or re-points.
  const [runLink] = useState(createRunLink);
  useEffect(() => {
    runLink.set(null);
  }, [runLink, agentId, open]);
  // A lane label's click filters the feed to its run; the filtered run's
  // label clears it.
  const toggleRunFilter = useCallback((sessionId: string) => {
    setRunFilter((prev) => (prev === sessionId ? null : sessionId));
  }, []);
  // Clearing the filter from the chip or with Esc moves the focus first,
  // so the chip's going does not drop it: to the run's lane label while
  // its lane is drawn, otherwise to the feed's rows.
  const feedRef = useRef<HTMLDivElement | null>(null);
  const clearRunFilter = useCallback(() => {
    if (runFilter === null) return;
    const lane = Array.from(
      swimScrollRef.current?.querySelectorAll<HTMLElement>("[data-run-lane-row]") ?? [],
    ).find((l) => l.getAttribute("data-run-id") === runFilter);
    const label = lane?.querySelector<HTMLElement>('button[data-testid="swimlane-run-lane-label"]');
    const target = label ?? feedRef.current?.querySelector<HTMLElement>('[data-testid="feed-body"]');
    target?.focus();
    setRunFilter(null);
  }, [runFilter]);
  useLayoutEffect(() => {
    if (!open) return;
    const el = swimScrollRef.current;
    if (el) snapToNow(el);
  }, [open, timeRange, scopedSessionIdsKey]);

  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent
        data-testid="per-agent-swimlane-modal"
        // Esc closes the innermost open layer first: the event drawer,
        // then the run drawer, then the feed's run filter, and only then
        // the modal.
        onEscapeKeyDown={(e) => {
          if (selectedEvent) {
            e.preventDefault();
            setSelectedEvent(null);
          } else if (selectedRunId) {
            e.preventDefault();
            setSelectedRunId(null);
          } else if (runFilter) {
            e.preventDefault();
            clearRunFilter();
          }
        }}
        className="max-w-[80vw]!"
        style={
          {
            width: "80vw",
            height: "80vh",
            maxHeight: "80vh",
            padding: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
            // The swimlane rows in here sit on the dialog's
            // ``--surface``, not the page's ``--bg``; a child row's
            // opaque label paints this colour under its tint.
            [SWIMLANE_LABEL_BACKDROP_VAR]: "var(--surface)",
          } as React.CSSProperties
        }
      >
        {agent && (
          <>
            <DialogTitle className="sr-only">
              {`${agent.agent_name} — swimlane`}
            </DialogTitle>

            {/* Header strip — identity + KPI totals + controls. */}
            <div
              data-testid="per-agent-swimlane-modal-header"
              style={{
                padding: "12px 16px",
                borderBottom: "1px solid var(--border)",
                background: "var(--surface)",
                display: "flex",
                flexDirection: "column",
                gap: 8,
              }}
            >
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 12,
                }}
              >
                <span
                  style={{
                    fontFamily: "var(--font-mono)",
                    fontSize: 14,
                    fontWeight: 600,
                    color: "var(--text)",
                  }}
                  data-testid="per-agent-swimlane-modal-name"
                >
                  {agent.agent_name}
                </span>
                <TopologyCell
                  agentId={agent.agent_id}
                  topology={agent.topology}
                />
                <AgentStatusBadge
                  state={agent.state}
                  testId="per-agent-swimlane-modal-status"
                  align="inline"
                />
                {/* Explicit close X — outside-click / Esc keep
                    working via Radix's Dialog onOpenChange, but
                    the X is the operator's visible affordance.
                    Reuses the ``.agent-status-chip`` hover +
                    focus-visible affordance from globals.css;
                    border + border-radius + background are owned
                    by that class so we keep only layout-specific
                    inline properties here. An inline ``border``
                    value would override the class's hover
                    border-color and silently kill the affordance.
                  */}
                <button
                  type="button"
                  onClick={onClose}
                  data-testid="per-agent-swimlane-modal-close"
                  aria-label="Close per-agent swimlane modal"
                  className="agent-status-chip"
                  style={{
                    marginLeft: "auto",
                    justifyContent: "center",
                    width: 28,
                    height: 28,
                    padding: 0,
                    color: "var(--text-secondary)",
                  }}
                >
                  <X size={16} aria-hidden="true" />
                </button>
              </div>

              {/* KPI totals + controls bar. */}
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 16,
                  flexWrap: "wrap",
                }}
              >
                <KpiTile
                  label="Tokens (7d)"
                  value={totals ? formatTokens(totals.tokens) : "—"}
                />
                <KpiTile
                  label="Latency p95 (7d)"
                  value={totals ? formatLatencyMs(totals.latency_p95_ms) : "—"}
                />
                <KpiTile
                  label="Errors (7d)"
                  value={totals ? totals.errors.toString() : "—"}
                />
                <KpiTile
                  label="Sessions (7d)"
                  value={totals ? totals.sessions.toString() : "—"}
                />
                {/* Same reading as the Agents table's cost cell:
                    ``Subscription`` when nothing was metered, the
                    amount with a partial marker otherwise. */}
                <KpiTile
                  label="Cost (7d)"
                  value={
                    <AgentCost
                      totals={totals}
                      testId="per-agent-swimlane-modal-cost"
                    />
                  }
                />

                {/* Time range picker. */}
                <div
                  data-testid="per-agent-swimlane-modal-time-range"
                  style={{
                    marginLeft: "auto",
                    display: "flex",
                    alignItems: "center",
                    gap: 4,
                  }}
                >
                  {TIME_RANGE_OPTIONS.map((r) => (
                    <button
                      key={r}
                      type="button"
                      onClick={() => setTimeRange(r)}
                      data-testid={`per-agent-swimlane-modal-time-${r}`}
                      data-active={timeRange === r ? "true" : undefined}
                      aria-pressed={timeRange === r}
                      style={{
                        fontFamily: "var(--font-mono)",
                        fontSize: 11,
                        padding: "2px 8px",
                        borderRadius: 3,
                        border: "1px solid",
                        borderColor:
                          timeRange === r ? "var(--accent)" : "var(--border)",
                        background:
                          timeRange === r
                            ? "color-mix(in srgb, var(--accent) 18%, transparent)"
                            : "transparent",
                        color:
                          timeRange === r
                            ? "var(--accent)"
                            : "var(--text-secondary)",
                        cursor: "pointer",
                      }}
                    >
                      {r}
                    </button>
                  ))}
                </div>

                {/* Show sub-agents toggle. Lone agents have nothing
                    to show so the toggle is disabled + off. */}
                <label
                  data-testid="per-agent-swimlane-modal-show-sub-agents"
                  style={{
                    display: "flex",
                    alignItems: "center",
                    gap: 6,
                    fontSize: 11,
                    color:
                      agent.topology === "lone"
                        ? "var(--muted-text)"
                        : "var(--text-secondary)",
                    fontFamily: "var(--font-mono)",
                  }}
                >
                  <input
                    type="checkbox"
                    checked={agent.topology !== "lone" && showSubAgents}
                    disabled={agent.topology === "lone"}
                    onChange={(e) => setShowSubAgents(e.target.checked)}
                    data-testid="per-agent-swimlane-modal-show-sub-agents-input"
                  />
                  Show sub-agents
                </label>
              </div>
            </div>

            {/* Swimlane body + live feed — mirrors Fleet.tsx's
                "swimlane on top, feed below" layout. The feed is
                scoped to ``scopedFlavors`` via the dedicated
                pipeline above so toggling Show sub-agents
                rescopes both the lanes and the feed in lockstep.
                A feed row click reuses the same
                ``setSelectedEvent`` setter the swimlane click
                does, so the event detail drawer mounted below
                opens identically from either surface. */}
            <div
              data-testid="per-agent-swimlane-modal-body"
              style={{
                flex: 1,
                overflow: "hidden",
                minHeight: 0,
                position: "relative",
                display: "flex",
                flexDirection: "column",
              }}
            >
              {/* The lane area: the scroll viewport, the "more above" cue
                  in its axis row's label cell, and the footer strip under
                  it while the lanes overflow. */}
              <div
                style={{
                  flex: 1,
                  minHeight: 0,
                  position: "relative",
                  display: "flex",
                  flexDirection: "column",
                }}
              >
                <div
                  ref={attachSwimScroll}
                  data-testid="per-agent-swimlane-modal-scroll"
                  // A scroller the keyboard can reach and scroll, as the
                  // Fleet's is.
                  tabIndex={0}
                  aria-label={`Run lanes of ${agent.agent_name}`}
                  className="focus-visible:outline-solid focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-(--accent)"
                  style={{ flex: 1, minHeight: 0, overflow: "auto" }}
                >
                  <Timeline
                    flavors={scopedFlavors}
                    timeRange={timeRange}
                    expandedAgentIds={expandedAgentIds}
                    viewportHeight={swimHeight}
                    laneViewport={laneViewport}
                    onRunLaneSpace={setLaneSpace}
                    onNodeClick={openMark}
                    runLink={runLink}
                    runFilter={runFilter}
                    onRunFilter={toggleRunFilter}
                  />
                </div>
                <LaneFoldCues
                  scrollEl={swimScrollEl}
                  lanesKey={laneSpace}
                  onOverflowChange={setLanesOverflow}
                />
              </div>
              <div
                ref={feedRef}
                data-testid="per-agent-swimlane-modal-feed"
                style={{
                  flexShrink: 0,
                  borderTop: "1px solid var(--border)",
                  background: "var(--bg)",
                }}
              >
                <LiveFeed
                  maxBodyHeight={feedCap}
                  bodyRef={feedBodyRef}
                  events={visibleFeedEvents}
                  onEventClick={setSelectedEvent}
                  runLink={runLink}
                  headerExtra={
                    runFilter ? (
                      <RunFilterChip runId={runFilter} onClear={clearRunFilter} />
                    ) : null
                  }
                  // A filter on a run with nothing in the window stays, so
                  // the feed does not flood with every run while the run
                  // is quiet; it says so, and the chip clears it.
                  emptyText={
                    runFilter
                      ? `No events from run ${truncateSessionId(runFilter)} in this window`
                      : undefined
                  }
                />
              </div>
            </div>

            {/* Event detail drawer — mounts inside the Dialog so
                it visually layers above the modal content.
                EventDetailDrawer is a motion (Framer Motion) position-
                fixed overlay (not a nested Radix Dialog), so no
                portal coordination is required; the drawer
                overlays the page on its own and the modal's
                Radix focus-trap stays out of its way. */}
            <ModalRunDrawer
              sessionId={selectedRunId}
              onClose={() => setSelectedRunId(null)}
              onSwitchSession={setSelectedRunId}
            />

            <EventDetailDrawer
              event={selectedEvent}
              onClose={() => setSelectedEvent(null)}
              onViewRun={(sessionId) => {
                setSelectedEvent(null);
                setSelectedRunId(sessionId);
              }}
            />

          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

/**
 * The run drawer inside the modal. The modal's live ticks merge into
 * ``eventsCache``, and the drawer re-reads the cache when its
 * ``version`` moves, so the cache's write count is its version. Kept
 * in its own component so a cache write re-renders the drawer, not the
 * modal and its swimlane.
 */
function ModalRunDrawer({
  sessionId,
  onClose,
  onSwitchSession,
}: {
  sessionId: string | null;
  onClose: () => void;
  onSwitchSession: (sessionId: string) => void;
}) {
  const cacheEpoch = useEventsCacheEpoch();
  return (
    <SessionDrawer
      sessionId={sessionId}
      onClose={onClose}
      version={sessionId ? cacheEpoch : 0}
      onSwitchSession={onSwitchSession}
    />
  );
}

/**
 * The Live feed's run filter, ``Run <id8> ×``: a button that clears it.
 * Its name starts with what it shows, so it can be spoken by its text.
 */
function RunFilterChip({ runId, onClear }: { runId: string; onClear: () => void }) {
  const id8 = truncateSessionId(runId);
  return (
    <button
      type="button"
      onClick={onClear}
      data-testid="feed-run-filter-chip"
      data-run-id={runId}
      aria-label={`Run ${id8}: clear the run filter`}
      className="inline-flex cursor-pointer items-center gap-1 rounded-full font-mono text-[11px] focus-visible:outline-solid focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-(--accent)"
      style={{
        padding: "1px 6px 1px 8px",
        border: "1px solid var(--accent-border)",
        background: "color-mix(in srgb, var(--accent) 12%, transparent)",
        // Text in the page's text colour, as the runs chip's: the accent
        // at 11 px falls short of 4.5:1 on its tint in the dark theme.
        // The border and the icon carry the accent.
        color: "var(--text)",
      }}
    >
      Run {id8}
      <X size={12} aria-hidden="true" style={{ color: "var(--accent)" }} />
    </button>
  );
}

function KpiTile({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div
      data-testid="per-agent-swimlane-modal-kpi-tile"
      style={{
        display: "flex",
        flexDirection: "column",
        minWidth: 90,
      }}
    >
      <span
        style={{
          fontSize: 10,
          fontWeight: 600,
          textTransform: "uppercase",
          letterSpacing: "0.06em",
          color: "var(--muted-text)",
        }}
      >
        {label}
      </span>
      <span
        style={{
          fontFamily: "var(--font-mono)",
          fontSize: 14,
          color: "var(--text)",
        }}
      >
        {value}
      </span>
    </div>
  );
}
