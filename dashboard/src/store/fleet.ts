import { create } from "zustand";
import type {
  AgentEvent,
  AgentSummary,
  CustomDirective,
  FlavorSummary,
  FleetUpdate,
  RecentSession,
  Session,
  SessionListItem,
  SessionState,
} from "@/lib/types";
import type { ContextFacets } from "@/types/context";
import {
  fetchCustomDirectives,
  fetchFleet,
  fetchSessions,
} from "@/lib/api";
import {
  advanceBucketEntry,
  seedBucketEntries,
} from "@/lib/fleet-ordering";
import { isAgentType, isClientType } from "@/lib/agent-identity";

// Locked agent_type vocabulary -- ``coding`` or ``production``. ``all`` suppresses
// the filter at the query layer.
export type AgentTypeFilter = "all" | "coding" | "production";

// How far back the Fleet-bootstrap session fetch looks.
//
// 24 hours is the "what did my fleet do today?" window. The FLEET
// OVERVIEW state-count rollup, the swimlane agent-row header counts,
// and the default swimlane event circles all feed from this fetch.
//
// Not to be confused with the Events page's default from-window,
// which is 7 days: the Events page is a history-view (answering
// "what happened in the last week?") while Fleet is a now-view
// (answering "what is running right now / did just run?"). The two
// defaults serve different questions.
//
// See the "last 24h" label in ``FleetPanel.tsx`` that surfaces
// this windowing to the user so the FLEET OVERVIEW counts vs.
// lifetime ``total_sessions`` asymmetry is not mysterious.
const SWIMLANE_LOOKBACK_MS = 24 * 60 * 60 * 1000; // 24 hours

// Live ``recent_sessions`` window cap on each agent row. Matches the
// /v1/fleet rollup window the API returns server-side — going wider
// risks unbounded growth across a long-running tab; going narrower
// could push a parent's session out of its own ``recent_sessions``
// on the very tick a child session_start lands and break the
// descendant lookup the /agents indent relies on. Lives at module
// scope so the constant is findable + justifiable without reading
// the WS-update branch that consumes it.
const RECENT_SESSIONS_WINDOW = 5;

/**
 * The load in flight, and the live updates that reach the page while it
 * is. The API reads the load's snapshot at some point while the request
 * is out, so an update broadcast after that read and received before the
 * response lands is newer than the snapshot that would overwrite it, and
 * the worker sends each state change once. While a load is in flight,
 * ``applyUpdate`` records the newest update per session in ``pending``;
 * the load re-applies them over its snapshot in the order of each
 * session's latest update, so an agent's state ends on the update that
 * arrived last. A re-applied run start the snapshot already counts is
 * not counted again. ``replaying`` is set while it does, so a replayed
 * run start of an agent the snapshot lacks (filtered out, or off the
 * page) does not ask for another load.
 *
 * One load of a ``view`` (page, page size, type filter) runs at a time.
 * A call for the view in flight sets ``again`` rather than starting a
 * second load, and one more load runs once the load in flight lands or
 * fails: every such caller (a new agent's run, a reconnect) still gets a
 * snapshot read after its call, and a stream of calls cannot keep every
 * load from landing. A load of another view (a type filter change)
 * supersedes the one in flight: ``seq`` numbers the loads, and a load
 * that is no longer the newest drops its result.
 */
const liveLoad: {
  seq: number;
  view: string | null;
  pending: Map<string, FleetUpdate> | null;
  again: boolean;
  replaying: boolean;
} = { seq: 0, view: null, pending: null, again: false, replaying: false };

interface FleetState {
  /** Agent-level rows for the Fleet table view and the sidebar
   *  AGENTS list. Sourced from GET /v1/fleet. */
  agents: AgentSummary[];
  /** Swimlane-shaped rows: one FlavorSummary per agent_id with the
   *  recent sessions under it. Built by load() from the agents
   *  roster + a fetchSessions() window. */
  flavors: FlavorSummary[];
  total: number;
  page: number;
  perPage: number;
  contextFacets: ContextFacets;
  customDirectives: CustomDirective[];
  shuttingDown: Set<string>;
  loading: boolean;
  error: string | null;
  selectedSessionId: string | null;
  agentTypeFilter: AgentTypeFilter;
  flavorFilter: string | null;
  /**
   * When each row last entered its current activity bucket (LIVE /
   * RECENT / IDLE). Keyed by ``agent_id`` so the swimlane (``flavors``
   * keyed on ``agent_id``) and the table (``agents`` keyed on
   * ``agent_id``) share the same map. Seeded on ``load`` from each
   * row's ``last_seen_at``; updated by ``applyUpdate`` only when a
   * row crosses a bucket boundary, so same-bucket events never cause
   * within-bucket reordering. See ``lib/fleet-ordering.ts``.
   */
  enteredBucketAt: Map<string, number>;

  load: (opts?: {
    page?: number;
    perPage?: number;
    agentType?: AgentTypeFilter;
  }) => Promise<void>;
  setAgentTypeFilter: (filter: AgentTypeFilter) => void;
  setFlavorFilter: (flavor: string | null) => void;
  /**
   * Last event received via the fleet WebSocket. Updated on every
   * event-bearing ``FleetUpdate`` for a run the page shows.
   * Subscribers (e.g. SessionDrawer's mcp_server_attached re-fetch
   * trigger) select this field and useEffect off it. The same
   * instance is shared across all subscribers — a subscriber that
   * wants to filter on event_type / session_id does so in its own
   * useEffect.
   */
  lastEvent: AgentEvent | null;
  /**
   * The ``agent_id`` of the session the broadcast carried with
   * ``lastEvent``, or null when it carried none. An event names its
   * flavor, a label, but not its agent; the per-agent summary cache
   * keys its live patch on this.
   */
  lastEventAgentId: string | null;
  /**
   * Dispatch — called from useFleet's WS handler for every
   * event-bearing message about a run the page shows. Replaces
   * ``lastEvent`` (and ``lastEventAgentId`` with it) so SessionDrawer
   * subscribers fire their re-fetch effect.
   */
  setLastEvent: (event: AgentEvent | null, agentId?: string | null) => void;
  /**
   * The events of the last batch of live updates, in the order they
   * arrived: each of them has been ``lastEvent`` in turn. For a component
   * that reads them as it renders: it renders once per batch, and
   * ``lastEvent`` would show it only the last of them. A store subscriber
   * hears of each ``lastEvent``.
   */
  lastEvents: AgentEvent[];
  setLastEvents: (events: AgentEvent[]) => void;
  /**
   * The latest state the live stream reported for a session, any
   * session, recorded before ``applyUpdate`` so it covers runs the
   * page does not show. The run drawer refetches when the run it
   * shows changes state or ends.
   */
  lastSessionChange: SessionChange | null;
  noteSessionChange: (session: Session) => void;
  /** Where the live stream of the page on screen stands (see
   *  ``LiveStream``). ``useFleet`` reports it. */
  liveStream: LiveStream;
  setLiveStream: (liveStream: LiveStream) => void;
  /**
   * Counts the catch-ups after the live stream reconnected. Views
   * that hold their own fetch (the run drawer) refetch when it moves.
   */
  resyncSeq: number;
  /** Refetch the fleet as the first load does, after the live stream
   *  reconnected, and tell views holding their own fetch to refetch. */
  resync: () => void;
  /** Who holds which agents (see ``holdAgents``). */
  held: ReadonlyMap<string, ReadonlySet<string>>;
  /** The agents in ``agents`` only because they are held: the fleet's
   *  own load did not bring them. */
  heldOnly: ReadonlySet<string>;
  /**
   * Keep agents in the store for as long as ``holder`` shows them,
   * whether or not they are among those the fleet load brings (the
   * ``perPage`` seen most recently). Live updates then reach their rows,
   * and the agent drawer, the swimlane modal and the topology pill find
   * them as they find any other. ``rows`` replaces what ``holder`` held
   * before, and the store's rows of the same agents; an empty list lets
   * go. ``since`` are the live updates that arrived while ``rows`` was
   * being fetched: one may be newer than the answer, so they are applied
   * over it.
   */
  holdAgents: (holder: string, rows: AgentSummary[], since?: Iterable<FleetUpdate>) => void;
  /** The last live update applied, for a view that keeps a list of its
   *  own. */
  lastUpdate: FleetUpdate | null;
  /** Apply a live update. Returns whether the page shows its run, so
   *  the caller can skip the event of a run the page does not show. */
  applyUpdate: (update: FleetUpdate) => boolean;
  selectSession: (id: string | null) => void;
  markShuttingDown: (sessionId: string) => void;
}

/**
 * Where a page's live stream stands. ``none``: the page holds none.
 * ``opening``: it was asked for and has not opened. ``late``: it still
 * has not after ``STREAM_OPEN_WAIT_MS``. ``open``: it has opened; losing
 * it later does not change this, since ``resync`` follows the reopening.
 */
export type LiveStream = "none" | "opening" | "late" | "open";

/** A session's state as one live update reported it. */
export interface SessionChange {
  session_id: string;
  state: SessionState;
  ended_at: string | null;
}

function listItemToSession(li: SessionListItem): Session {
  // Swimlane code consumes ``Session`` (from types.ts), not
  // ``SessionListItem``. The fields overlap except for framework.
  // last_seen_at is the run's last signal as the API returns it: a
  // lost run, and one the orphan-timeout reaper closed, end there on
  // the swimlane. ended_at / now only stand in for a row without it.
  const now = new Date().toISOString();
  return {
    session_id: li.session_id,
    flavor: li.flavor,
    agent_type: li.agent_type,
    agent_id: li.agent_id ?? null,
    agent_name: li.agent_name ?? null,
    client_type: li.client_type ?? null,
    host: li.host ?? null,
    framework: null,
    model: li.model,
    state: li.state,
    started_at: li.started_at,
    last_seen_at: li.last_seen_at ?? li.ended_at ?? now,
    ended_at: li.ended_at,
    // The close reasons tell the swimlane a run the reaper closed
    // (``orphan_timeout``) when its session_end is not loaded.
    close_reasons: li.close_reasons,
    tokens_used: li.tokens_used,
    token_limit: li.token_limit ? Number(li.token_limit) : null,
    context: (li.context ?? {}) as Record<string, unknown>,
    capture_enabled: li.capture_enabled,
    token_name: li.token_name ?? null,
    // Preserve sub-agent linkage so SwimLane's
    // ``deriveRelationship`` (and any other downstream consumer)
    // can render the relationship pill, the L8 lost-dot, and the
    // SubAgentsTab's parent / child links off the same Session
    // shape that read directly from the session-detail endpoint.
    // Stripping these fields silently drops every sub-agent
    // surface on the swimlane — a gap that surfaced when the seeded
    // sub-agent fixtures rendered without pills.
    parent_session_id: li.parent_session_id ?? null,
    agent_role: li.agent_role ?? null,
  };
}

// Inverse of ``recentSessionToSession``: convert a full ``Session``
// shape (the WebSocket envelope's ``update.session`` payload) into
// the leaner ``RecentSession`` projection that lives on
// ``AgentSummary.recent_sessions``. Lets ``applyUpdate`` keep
// ``recent_sessions`` patched live so the parent / child linkage
// (the topology pill, the agent drawer's links) has the run's
// ``parent_session_id`` immediately — without waiting for the
// next ``load()`` refetch to repopulate the rollup. Without it the
// resolver only sees fresh ``parent_session_id`` linkage after a
// full browser refresh; that's the regression this helper
// addresses.
function sessionToRecentSession(
  s: Session,
  parentAgentID?: string | null,
): RecentSession {
  // ``RecentSession.agent_type`` is the closed ``AgentType`` union,
  // while the WS-wire ``Session.agent_type`` is typed ``string``.
  // Validate through the dedicated type-guard so a malformed
  // upstream cannot smuggle an out-of-vocabulary value onto a
  // typed field downstream consumers narrow on; default to
  // ``"coding"`` (the worker's conservative fallback when an
  // agent's first event arrives without a declared type).
  return {
    session_id: s.session_id,
    flavor: s.flavor,
    agent_type: isAgentType(s.agent_type) ? s.agent_type : "coding",
    agent_id: s.agent_id ?? null,
    agent_name: s.agent_name ?? null,
    client_type: s.client_type ?? null,
    host: s.host ?? null,
    model: s.model ?? null,
    framework: s.framework ?? null,
    state: s.state,
    started_at: s.started_at,
    ended_at: s.ended_at ?? null,
    last_seen_at: s.last_seen_at ?? s.ended_at ?? s.started_at,
    tokens_used: s.tokens_used,
    token_limit: s.token_limit ?? null,
    capture_enabled: s.capture_enabled ?? false,
    parent_session_id: s.parent_session_id ?? null,
    parent_agent_id: parentAgentID ?? null,
    agent_role: s.agent_role ?? null,
    close_reasons: s.close_reasons,
  };
}

// ``RecentSession`` (the /v1/fleet embedded rollup) carries a leaner
// column set than ``SessionListItem`` — no context blob, no
// token_name, no per-session enrichment arrays. The swimlane only
// needs the swimlane-row fields (state / started_at / ended_at /
// last_seen_at / tokens / sub-agent linkage) which both shapes
// share. Synthesise ``last_seen_at`` the same way ``listItemToSession``
// does so an unended session sorts as "still recent" without a
// missing-value fallback further downstream.
function recentSessionToSession(r: RecentSession): Session {
  const now = new Date().toISOString();
  return {
    session_id: r.session_id,
    flavor: r.flavor,
    agent_type: r.agent_type,
    agent_id: r.agent_id ?? null,
    agent_name: r.agent_name ?? null,
    client_type: r.client_type ?? null,
    host: r.host ?? null,
    framework: null,
    model: r.model ?? null,
    state: r.state,
    started_at: r.started_at,
    last_seen_at: r.last_seen_at ?? r.ended_at ?? now,
    ended_at: r.ended_at ?? null,
    tokens_used: r.tokens_used,
    token_limit: r.token_limit ?? null,
    context: {},
    capture_enabled: r.capture_enabled,
    token_name: null,
    parent_session_id: r.parent_session_id ?? null,
    agent_role: r.agent_role ?? null,
    // A run the reaper closed is older than the 24 h sessions page, so
    // the rollup is where the swimlane learns of the reap.
    close_reasons: r.close_reasons,
  };
}

/** Whether a live update is the agent doing something. A run starting
 *  always is: the hub types an update ``session_start`` only for that
 *  event. The worker also announces state changes it makes itself: the
 *  reconciler marking a run stale or lost, or a child's event reviving
 *  its parent, arrive with no event; the reaper's close of a run silent
 *  past the orphan timeout arrives with the synthetic ``session_end`` it
 *  wrote, whose ``close_reason`` is ``orphan_timeout``. Ingestion
 *  accepts that value from any client, but only the worker's reaper
 *  sends it in practice. Neither refreshes an agent's last-seen time,
 *  moves it between activity buckets, or floats its parent's cluster. */
function isActivity(update: FleetUpdate): boolean {
  if (update.type === "session_start") return true;
  const event = update.last_event;
  if (!event) return false;
  return !(
    event.event_type === "session_end" &&
    event.payload?.close_reason === "orphan_timeout"
  );
}

/** Every agent id some holder holds (see ``holdAgents``). */
function heldIds(held: ReadonlyMap<string, ReadonlySet<string>>): Set<string> {
  return new Set([...held.values()].flatMap((ids) => [...ids]));
}

/** Whether a swimlane row of this page holds the run. */
function holdsRun(flavors: FlavorSummary[], sessionId: string): boolean {
  return flavors.some((f) => f.sessions.some((s) => s.session_id === sessionId));
}

/** The later of two ISO timestamps; a missing or unparseable one loses.
 *  A row's ``last_seen_at`` only moves forward: a live update for an
 *  older run, or a state change, must not pull it back. */
function laterTimestamp(
  a: string | undefined,
  b: string | undefined,
): string | undefined {
  const ta = a ? Date.parse(a) : Number.NaN;
  const tb = b ? Date.parse(b) : Number.NaN;
  if (Number.isNaN(tb)) return a;
  if (Number.isNaN(ta)) return b;
  return tb > ta ? b : a;
}

/** ``recent_sessions`` with the updated run's entry, when it holds one,
 *  refreshed from the live session row. */
function refreshRecentSession(
  recent: RecentSession[] | undefined,
  s: Session,
): RecentSession[] | undefined {
  if (!recent?.some((r) => r.session_id === s.session_id)) return recent;
  return recent.map((r) =>
    r.session_id === s.session_id
      ? {
          ...r,
          state: s.state,
          ended_at: s.ended_at ?? null,
          last_seen_at: s.last_seen_at || r.last_seen_at,
          tokens_used: s.tokens_used,
          close_reasons: s.close_reasons ?? r.close_reasons,
        }
      : r,
  );
}

/** A run's ``started_at`` in ms, oldest possible when it does not parse. */
function startedMs(run: { started_at: string }): number {
  const t = Date.parse(run.started_at);
  return Number.isNaN(t) ? Number.NEGATIVE_INFINITY : t;
}

/**
 * Whether a run start adds a run to the agent's ``total_sessions``.
 * The server counts a run once, when its row is first inserted; a start
 * of a run the agent already has is a re-attachment (a resumed Claude
 * Code session, a late OpenTelemetry record re-opening a closed run).
 * ``recent`` is the agent's ``RECENT_SESSIONS_WINDOW`` newest runs by
 * ``started_at``. A start of a run in that window is a re-attachment
 * (or the same start again). A re-attachment keeps the run's
 * ``started_at`` while a new run starts now, so once the window is full
 * a start of a run that started before the window's oldest run is a
 * re-attachment too. The page cannot tell that from the first start of
 * a genuinely new run with an old ``started_at`` (an OpenTelemetry
 * session created late from an old record), which it then does not
 * count either; the next fleet load corrects the count.
 */
function startCountsNewRun(recent: RecentSession[] | undefined, run: Session): boolean {
  const window = recent ?? [];
  if (window.some((r) => r.session_id === run.session_id)) return false;
  if (window.length < RECENT_SESSIONS_WINDOW) return true;
  return startedMs(run) >= Math.min(...window.map(startedMs));
}

/** ``recent_sessions`` after a run start: the agent's
 *  ``RECENT_SESSIONS_WINDOW`` newest runs by ``started_at``, as the API
 *  builds it. A new run starts now and leads it; a re-attached run keeps
 *  its place, and one older than a full window's oldest run stays out. */
function recentAfterStart(
  recent: RecentSession[] | undefined,
  started: RecentSession,
): RecentSession[] {
  return [started, ...(recent ?? []).filter((r) => r.session_id !== started.session_id)]
    .sort((a, b) => startedMs(b) - startedMs(a) || 0)
    .slice(0, RECENT_SESSIONS_WINDOW);
}

/** A session's ``context.telemetry`` when it is a string, else null:
 *  the value an agent row built from a live update carries as its
 *  ``telemetry``. */
function contextTelemetry(session: Session): string | null {
  const t = session.context?.telemetry;
  return typeof t === "string" ? t : null;
}

function buildFlavors(
  agents: AgentSummary[],
  recentSessions: SessionListItem[],
): FlavorSummary[] {
  const byAgent = new Map<string, Session[]>();
  for (const li of recentSessions) {
    if (!li.agent_id) continue;
    const bucket = byAgent.get(li.agent_id) ?? [];
    bucket.push(listItemToSession(li));
    byAgent.set(li.agent_id, bucket);
  }
  return agents
    // Filter out orphan agent rows: agents with no sessions. They
    // accumulate from prior test runs (sessions truncated /
    // pruned / never landed) and from production crashes that
    // upserted an agent record before any session_start landed.
    // The swimlane drawer can't drill into them -- expanding the
    // row reads ``"No sessions to display for this agent."`` and
    // becomes a dead-end. Per the design
    // principle ("if an agent is visible in the swimlane, its
    // sessions must always be accessible from there"), agents
    // without any session history don't belong in the swimlane
    // surface at all. They're still queryable via the Investigate
    // page or admin tooling; the swimlane just doesn't list them.
    //
    // ``total_sessions`` is a counter the worker maintains, so it
    // is not the only witness: an agent whose ``recent_sessions``
    // carries a session is kept even when the counter reads 0, and a
    // counter that drifted can never hide a live agent.
    .filter(
      (a) => a.total_sessions > 0 || (a.recent_sessions?.length ?? 0) > 0,
    )
    .map((a) => {
      // Merge the embedded /v1/fleet rollup with the paginated
      // /v1/sessions slice. The embedded shape carries this agent's
      // most-recent N sessions regardless of where they fall in the
      // global 100-row sessions page — without it, a sub-agent
      // whose session was upserted hours ago renders an empty
      // swimlane row (no event circles, no spawn anchor for the
      // connector overlay). The paginated slice fills in younger
      // sessions that may not have made the per-agent top-N cut.
      //
      // Merge precedence: paginated wins when both shapes carry the
      // same session_id. The paginated SessionListItem is the
      // richer projection (carries ``context`` and ``token_name``;
      // the lean ``RecentSession`` omits both). Without the
      // preference, the embedded entry would shadow the paginated
      // one and the swimlane label strip's OS / orchestration /
      // provider icons (derived from ``mostRecentSession.context``)
      // would silently disappear for any agent whose session
      // happens to be in both shapes.
      const paginated = byAgent.get(a.agent_id) ?? [];
      const embedded = (a.recent_sessions ?? []).map(recentSessionToSession);
      const merged = new Map<string, Session>();
      for (const s of embedded) merged.set(s.session_id, s);
      for (const s of paginated) merged.set(s.session_id, s);
      const sessions = Array.from(merged.values());
      const active = sessions.filter((s) => s.state === "active").length;
      return {
        // The ``flavor`` field carries the agent_id so swimlane rows
        // key by agent without reshaping every downstream component.
        // The display label reads ``agent_name`` when present.
        flavor: a.agent_id,
        agent_type: a.agent_type,
        session_count: a.total_sessions,
        active_count: active,
        tokens_used_total: Number(a.total_tokens),
        sessions,
        agent_id: a.agent_id,
        agent_name: a.agent_name,
        client_type: a.client_type,
        user: a.user,
        hostname: a.hostname,
        last_seen_at: a.last_seen_at,
        telemetry: a.telemetry ?? null,
      };
    });
}

export const useFleetStore = create<FleetState>((set, get) => ({
  agents: [],
  flavors: [],
  total: 0,
  page: 1,
  perPage: 200,
  contextFacets: {},
  customDirectives: [],
  shuttingDown: new Set<string>(),
  loading: false,
  error: null,
  selectedSessionId: null,
  agentTypeFilter: "all",
  flavorFilter: null,
  lastEvent: null,
  lastEventAgentId: null,
  lastEvents: [],
  lastSessionChange: null,
  liveStream: "none",
  resyncSeq: 0,
  held: new Map(),
  heldOnly: new Set(),
  lastUpdate: null,
  enteredBucketAt: new Map<string, number>(),

  load: async (opts = {}) => {
    const page = opts.page ?? 1;
    const perPage = opts.perPage ?? get().perPage;
    const filter = opts.agentType ?? get().agentTypeFilter;
    const apiFilter = filter === "all" ? undefined : filter;
    const view = `${page}/${perPage}/${filter}`;

    // This view's load is in flight: load once more after it (see
    // liveLoad). The call resolves now; its snapshot comes with that load.
    if (liveLoad.pending && liveLoad.view === view) {
      liveLoad.again = true;
      return;
    }

    // Updates applied before this load started are already in the
    // snapshot it is about to read; only those arriving from now on can
    // be newer than it. Calls that asked for a load before now are
    // answered by this one too.
    const seq = ++liveLoad.seq;
    liveLoad.view = view;
    liveLoad.pending = new Map();
    liveLoad.again = false;

    set({ loading: true, error: null, agentTypeFilter: filter });

    try {
      const since = new Date(Date.now() - SWIMLANE_LOOKBACK_MS).toISOString();
      // Parallel fetch: agents roster (table + sidebar), recent
      // sessions (swimlane grouping), directive registry.
      const [fleet, sessions, directives] = await Promise.all([
        fetchFleet(page, perPage, apiFilter),
        // Server caps the sessions page at 100; the swimlane sources
        // its rows from the agents roster (fetchFleet) so 100 recent
        // sessions is plenty to populate event circles in the rows
        // the user can actually see. Fleets with a higher burst would
        // rely on WebSocket updates to fill in missing circles.
        fetchSessions({
          from: since,
          agent_type: apiFilter ? [apiFilter] : undefined,
          limit: 100,
          offset: 0,
          // Bring in parents of any child sessions that land in
          // the 100-row window even when the parent is older
          // than the swimlane lookback (or otherwise outside
          // the LIMIT cliff). Without this, a sub-agent whose
          // parent fell off the page renders as topology="lone"
          // and the connector overlay drops the relationship.
          // NOTE: with this flag the response's ``total`` may be
          // less than ``sessions.length`` -- the augmented
          // parents ride along outside the total accounting.
          include_parents: true,
        }),
        fetchCustomDirectives().catch(() => [] as CustomDirective[]),
      ]);

      // A load of another view started meanwhile: this snapshot is for
      // a view the page no longer shows, and the updates arriving now
      // are recorded for that load.
      if (seq !== liveLoad.seq) return;
      const replay = liveLoad.pending;
      liveLoad.pending = null;

      // Belt-and-suspenders: the API contract says agents is an
      // array, but a nil-slice Go return becomes JSON null, which
      // crashes every ``.map`` below. Guard once here so every
      // downstream consumer (buildFlavors, seedBucketEntries,
      // Fleet/Investigate readers) sees a real array. Same story
      // for ``sessions.sessions``.
      const safeAgents = fleet.agents ?? [];
      const safeSessions = sessions.sessions ?? [];
      // Agents a view holds stay, with the runs their rows have.
      const loaded = new Set(safeAgents.map((a) => a.agent_id));
      const before = get();
      const heldOnly = new Set([...heldIds(before.held)].filter((id) => !loaded.has(id)));
      const agents = [...safeAgents, ...before.agents.filter((a) => heldOnly.has(a.agent_id))];
      set({
        agents,
        heldOnly,
        total: fleet.total,
        page: fleet.page,
        perPage: fleet.per_page,
        contextFacets: fleet.context_facets ?? {},
        flavors: [
          ...buildFlavors(safeAgents, safeSessions),
          ...before.flavors.filter((f) => heldOnly.has(f.flavor)),
        ],
        customDirectives: directives,
        loading: false,
        // Seed the bucket-entry map from the loaded roster. Every
        // row starts out having "just entered" its current bucket
        // at its server-reported last_seen_at; subsequent
        // applyUpdate calls only advance the entry on bucket
        // crossings, so within-bucket ordering stays stable.
        enteredBucketAt: seedBucketEntries(
          agents.map((a) => ({
            id: a.agent_id,
            lastSeenAt: a.last_seen_at,
          })),
        ),
      });

      // Re-apply what arrived while the snapshot was in flight: the
      // newest update per session, each with its full session row and
      // its agent's state.
      liveLoad.replaying = true;
      try {
        for (const update of replay?.values() ?? []) get().applyUpdate(update);
      } finally {
        liveLoad.replaying = false;
      }
    } catch (e) {
      if (seq !== liveLoad.seq) return;
      liveLoad.pending = null;
      set({ error: (e as Error).message, loading: false });
    }

    // Calls made while this load was in flight asked for a snapshot read
    // after them. After a failed load too: a reconnect's catch-up that
    // waited on a load the restarting API failed must still run.
    if (liveLoad.again) {
      liveLoad.again = false;
      void get().load({ page, perPage, agentType: filter });
    }
  },

  setAgentTypeFilter: (filter: AgentTypeFilter) => {
    void get().load({ page: 1, agentType: filter });
  },

  setFlavorFilter: (flavor: string | null) => {
    set({ flavorFilter: flavor });
  },

  applyUpdate: (update: FleetUpdate) => {
    // A load in flight re-applies this over its snapshot (see liveLoad).
    // The session moves to the end, so the replay follows the order of
    // each session's latest update, and an agent's state ends on the
    // update that arrived last.
    if (liveLoad.pending) {
      liveLoad.pending.delete(update.session.session_id);
      liveLoad.pending.set(update.session.session_id, update);
    }
    const { flavors, agents, shuttingDown, enteredBucketAt } = get();
    const activity = isActivity(update);
    // The swimlane shows a state change the worker made only for a run
    // it holds: adding the run would draw one the reaper closed after a
    // day of silence as if it had just ended. The agent's row below is
    // still patched, since its badge counts runs this page never loaded.
    const shown = activity || holdsRun(flavors, update.session.session_id);
    // The swimlane row key is agent_id (stored under the legacy
    // ``flavor`` field name). Updates for sessions without an
    // agent_id (legacy rows awaiting enrichment) land under the
    // session's flavor string as a fallback so they still render.
    const agentKey = update.session.agent_id ?? update.session.flavor;
    const isNewAgent = !flavors.some((f) => f.flavor === agentKey);
    const updated = shown
      ? applySessionUpdate(flavors, update.session, agentKey)
      : flavors;

    let nextShuttingDown = shuttingDown;
    if (
      update.session.state === "closed" &&
      shuttingDown.has(update.session.session_id)
    ) {
      nextShuttingDown = new Set(shuttingDown);
      nextShuttingDown.delete(update.session.session_id);
    }

    set({
      flavors: updated,
      shuttingDown: nextShuttingDown,
      // A replayed update has been announced when it arrived.
      ...(liveLoad.replaying ? {} : { lastUpdate: update }),
    });

    if (update.type === "session_start" && isNewAgent && !liveLoad.replaying) {
      // A brand-new agent: refetch directives (which are flavor /
      // agent-scoped) and pull the refreshed agent roster so the
      // table view gains the row without a hard refresh. Best-effort
      // -- failures swallowed. Not while a load re-applies the updates
      // that arrived during it: its snapshot is that roster, and an
      // agent it lacks (filtered out) would start the load again.
      fetchCustomDirectives()
        .then((directives) => set({ customDirectives: directives }))
        .catch(() => {
          /* directive refresh is best-effort */
        });
      // While a load of this view is in flight, this asks for one more
      // after it (see liveLoad): its snapshot may predate the agent.
      void get().load({ page: get().page, agentType: get().agentTypeFilter });
    }

    // Mirror the server-side rollup so the Fleet table + bucket sort
    // react to every live event, not just session_start. Previously
    // only session_start bumped agents[]; tool_call / post_call /
    // heartbeat updates left the array frozen until the next full
    // load(), which was what made the table view drift out of sync
    // with the swimlane under WebSocket traffic.
    //
    // The topology pill and the agent drawer's links also depend on this
    // path: they resolve the parent / child linkage by walking
    // ``AgentSummary.recent_sessions[*]``,
    // so the live patch below has to keep ``recent_sessions`` in sync
    // (head-prepend the new session, drop the tail past the 5-row
    // window the API uses). For a brand-new agent that has no row
    // yet, the ``load()`` refetch kicked off above is async and can
    // race the table render — so we ALSO eagerly synthesise a
    // minimal ``AgentSummary`` here from the WS payload, populating
    // ``recent_sessions`` with the new session at index 0. That
    // gives them everything they need to name the agent's parent
    // on first paint; the in-flight ``load()`` overwrites
    // the row with the authoritative shape a beat later.
    if (update.session.agent_id) {
      const aid = update.session.agent_id;
      const now = Date.now();
      const nowIso = new Date(now).toISOString();
      const priorAgent = agents.find((a) => a.agent_id === aid);
      const isStart = update.type === "session_start";

      // Resolve parent_session_id → parent_agent_id at the moment
      // the session_start lands, so the synthesised / patched
      // RecentSession row carries the same projection the
      // /v1/fleet API populates server-side. Walks every agent's
      // recent_sessions for a session_id match. When the parent
      // session isn't in any agent's recent_sessions window yet
      // (the linkage races a parent refresh), the projection
      // stays null and the next /v1/fleet refetch fills it in.
      const parentAgentID = update.session.parent_session_id
        ? agents.find((cand) =>
            (cand.recent_sessions ?? []).some(
              (rs) => rs.session_id === update.session.parent_session_id,
            ),
          )?.agent_id ?? null
        : null;

      let nextAgents: AgentSummary[] = agents;

      if (priorAgent) {
        // Existing agent — patch in the same fields as before AND
        // head-prepend the new session into recent_sessions on
        // session_start so parent_session_id stays resolvable
        // without a full refetch. A non-start update refreshes the
        // existing entry's state, ended_at and last_seen_at.
        //
        // Only activity refreshes last_seen_at. The agent's state is
        // the API's rollup, which the hub sends with every update
        // (``agent_state``): it counts every run of the agent, where
        // this page holds only its newest ones and the last day's.
        // It drops from active once the agent's last live run goes
        // stale, lost or closed, and comes back when one revives.
        nextAgents = agents.map((a) => {
          if (a.agent_id !== aid) return a;
          // A run start counts a new run, unless it re-attaches one the
          // agent has: a run the row's window holds (a start re-applied
          // over a snapshot that counted it, the same start arriving
          // twice, a resume), or one older than a full window.
          const countsNewRun =
            isStart && startCountsNewRun(a.recent_sessions, update.session);
          const recentSessions = isStart
            ? recentAfterStart(
                a.recent_sessions,
                sessionToRecentSession(update.session, parentAgentID),
              )
            : refreshRecentSession(a.recent_sessions, update.session);
          return {
            ...a,
            total_sessions: countsNewRun ? a.total_sessions + 1 : a.total_sessions,
            last_seen_at: activity ? nowIso : a.last_seen_at,
            state: update.agent_state || a.state,
            // A new run is the agent's latest session, so its
            // context names the agent's source from now on.
            telemetry:
              isStart && update.session.context
                ? contextTelemetry(update.session)
                : a.telemetry,
            recent_sessions: recentSessions,
          };
        });
      } else if (isStart) {
        // Brand-new agent — synthesise a row so the table can render
        // the agent (and its indent if it carries parent_session_id)
        // on this tick. ``load()`` kicked off above will replace
        // this row with the authoritative shape including
        // total_tokens, topology, framework attribution etc;
        // until then the synthetic row covers the descendant
        // resolver's requirements.
        // Narrow the WS-wire ``agent_type`` / ``client_type`` strings
        // to the closed unions ``AgentType`` / ``ClientType`` via the
        // dedicated type-guards (a stale sensor or a hand-rolled
        // wire client could ship a value outside the vocabulary;
        // letting that land on a discriminated-union field would
        // silently break downstream consumers that narrow on it).
        // Fallbacks match the conservative defaults the worker
        // uses when an agent's first event arrives without a
        // declared type.
        const synthAgentType = isAgentType(update.session.agent_type)
          ? update.session.agent_type
          : "coding";
        // An unknown or missing client_type stays null (no client
        // pill), never a guessed value.
        const synthClientType = isClientType(update.session.client_type)
          ? update.session.client_type
          : null;
        const synth: AgentSummary = {
          agent_id: aid,
          agent_name: update.session.agent_name ?? "—",
          agent_type: synthAgentType,
          client_type: synthClientType,
          user: "",
          hostname: update.session.host ?? "",
          first_seen_at: nowIso,
          last_seen_at: nowIso,
          total_sessions: 1,
          total_tokens: 0,
          state: update.agent_state || "active",
          topology: update.session.parent_session_id ? "child" : "lone",
          telemetry: contextTelemetry(update.session),
          recent_sessions: [
            sessionToRecentSession(update.session, parentAgentID),
          ],
        };
        nextAgents = [...agents, synth];
      }

      if (nextAgents !== agents) {
        // Only activity can move the agent into a fresher bucket; a
        // state change leaves its last_seen_at, and so its bucket, as
        // they were.
        const nextEntries = activity
          ? advanceBucketEntry(
              enteredBucketAt,
              aid,
              priorAgent?.last_seen_at,
              nowIso,
              now,
            )
          : enteredBucketAt;
        set({
          agents: nextAgents,
          enteredBucketAt:
            nextEntries === enteredBucketAt ? enteredBucketAt : nextEntries,
        });
      }
    }

    // A sub-agent event makes the whole parent + sub-agent cluster
    // operationally fresh. The backend already bumps the parent
    // SESSION's last_seen_at (parent-bump propagation), but the WS
    // envelope carries only the child's session — so the parent's
    // swimlane row would otherwise stay frozen in its stale/idle
    // bucket and the cluster would not bubble up. Resolve the parent
    // agent from the child's parent_session_id and bump both its
    // flavor last_seen_at (lifts the cluster out of the IDLE bucket,
    // which bucketFor keys on last_seen_at) and its enteredBucketAt
    // entry (floats it to the top within LIVE / RECENT). Best-effort:
    // if the parent row is not loaded yet the bump is skipped and
    // self-heals on the next load() (parents of in-window children
    // ride along via the include_parents fetch flag). A child's state
    // change is not activity and bumps nothing; a parent its child
    // revived arrives as its own update.
    const parentSessionId = update.session.parent_session_id;
    if (parentSessionId && activity) {
      const state = get();
      const parentFlavor = state.flavors.find((f) =>
        f.sessions.some((s) => s.session_id === parentSessionId),
      );
      if (parentFlavor && parentFlavor.flavor !== agentKey) {
        const now = Date.now();
        const nowIso = new Date(now).toISOString();
        const bumpedFlavors = state.flavors.map((f) =>
          f.flavor === parentFlavor.flavor
            ? { ...f, last_seen_at: nowIso }
            : f,
        );
        const bumpedEntries = advanceBucketEntry(
          state.enteredBucketAt,
          parentFlavor.flavor,
          parentFlavor.last_seen_at,
          nowIso,
          now,
        );
        set({
          flavors: bumpedFlavors,
          enteredBucketAt:
            bumpedEntries === state.enteredBucketAt
              ? state.enteredBucketAt
              : bumpedEntries,
        });
      }
    }
    return shown;
  },

  holdAgents: (holder, rows, since = []) => {
    const before = get();
    const held = new Map(before.held);
    if (rows.length > 0) held.set(holder, new Set(rows.map((a) => a.agent_id)));
    else held.delete(holder);
    const wanted = heldIds(held);
    const dropped = (id: string) => before.heldOnly.has(id) && !wanted.has(id);

    const given = new Map(rows.map((a) => [a.agent_id, a]));
    const known = new Set(before.agents.map((a) => a.agent_id));
    const added = rows.filter((a) => !known.has(a.agent_id));
    // An agent the page did not know may have a swimlane row all the same,
    // with the one run a live event named: it keeps that run.
    const addedFlavors = buildFlavors(added, []).map((f) => {
      const runs = before.flavors.find((b) => b.flavor === f.flavor)?.sessions ?? [];
      const ids = new Set(runs.map((s) => s.session_id));
      return { ...f, sessions: [...runs, ...f.sessions.filter((s) => !ids.has(s.session_id))] };
    });
    const addedIds = new Set(addedFlavors.map((f) => f.flavor));
    set({
      held,
      heldOnly: new Set(
        [...before.heldOnly, ...added.map((a) => a.agent_id)].filter((id) => wanted.has(id)),
      ),
      agents: [
        ...before.agents
          .filter((a) => !dropped(a.agent_id))
          .map((a) => given.get(a.agent_id) ?? a),
        ...added,
      ],
      flavors: [
        ...before.flavors.filter((f) => !dropped(f.flavor) && !addedIds.has(f.flavor)),
        ...addedFlavors,
      ],
    });
    liveLoad.replaying = true;
    try {
      for (const update of since) {
        if (given.has(update.session.agent_id ?? "")) get().applyUpdate(update);
      }
    } finally {
      liveLoad.replaying = false;
    }
  },

  selectSession: (id) => set({ selectedSessionId: id }),

  setLastEvent: (event, agentId = null) =>
    set({ lastEvent: event, lastEventAgentId: agentId }),

  setLastEvents: (events) => set({ lastEvents: events }),

  noteSessionChange: (session) =>
    set({
      lastSessionChange: {
        session_id: session.session_id,
        state: session.state,
        ended_at: session.ended_at ?? null,
      },
    }),

  setLiveStream: (liveStream) => set({ liveStream }),

  resync: () => {
    // The roster first: the Agents page answers the count with a request
    // per summary, which the roster would otherwise wait behind.
    void get().load();
    set({ resyncSeq: get().resyncSeq + 1 });
  },

  markShuttingDown: (sessionId) => {
    const next = new Set(get().shuttingDown);
    next.add(sessionId);
    set({ shuttingDown: next });
  },

}));

function applySessionUpdate(
  flavors: FlavorSummary[],
  session: Session,
  agentKey: string,
): FlavorSummary[] {
  const exists = flavors.some((f) => f.flavor === agentKey);

  if (!exists) {
    return [
      ...flavors,
      {
        flavor: agentKey,
        agent_type: session.agent_type,
        session_count: 1,
        active_count: session.state === "active" ? 1 : 0,
        tokens_used_total: session.tokens_used,
        sessions: [session],
        agent_id: session.agent_id ?? undefined,
        agent_name: session.agent_name ?? undefined,
        client_type: session.client_type ?? undefined,
        last_seen_at: session.last_seen_at,
        telemetry: contextTelemetry(session),
      },
    ];
  }

  return flavors.map((f) => {
    if (f.flavor !== agentKey) return f;
    // The update replaces the run's row, but keeps the close reasons the
    // page knew when the update's row lacks them (an API older than the
    // field): the swimlane reads a reaped close from them.
    const sessions = f.sessions.map((s) =>
      s.session_id === session.session_id
        ? { ...session, close_reasons: session.close_reasons ?? s.close_reasons }
        : s,
    );
    if (!sessions.some((s) => s.session_id === session.session_id)) {
      sessions.unshift(session);
    }
    return {
      ...f,
      sessions,
      session_count: sessions.length,
      active_count: sessions.filter((s) => s.state === "active").length,
      tokens_used_total: sessions.reduce((sum, s) => sum + s.tokens_used, 0),
      // Promote identity fields from the update if the row had none
      // (e.g. a fallback row built from session.flavor before the
      // session's first enriched update arrived).
      agent_id: f.agent_id ?? session.agent_id ?? undefined,
      agent_name: f.agent_name ?? session.agent_name ?? undefined,
      client_type: f.client_type ?? session.client_type ?? undefined,
      // The row's last activity across its runs: an update for an
      // older run, or a state change the worker made, never moves it
      // back.
      last_seen_at: laterTimestamp(f.last_seen_at, session.last_seen_at),
      telemetry: newestTelemetry(sessions, f.telemetry ?? null),
    };
  });
}

/** The agent row's ``telemetry`` after a live update: the newest
 *  session's ``context.telemetry`` when that session carries its
 *  context, else the row's current value. A session built from the
 *  fleet's ``recent_sessions`` gets an empty ``{}`` context placeholder
 *  (the rollup omits the column), which says nothing about the source,
 *  so it counts as unknown like a missing context. */
function newestTelemetry(sessions: Session[], current: string | null): string | null {
  let newest: Session | null = null;
  for (const s of sessions) {
    if (!newest || Date.parse(s.started_at) > Date.parse(newest.started_at)) newest = s;
  }
  return newest && carriesContext(newest) ? contextTelemetry(newest) : current;
}

/** True when the session carries a non-empty ``context``. An empty one
 *  names no source: it is the placeholder of a session whose context
 *  this page never loaded, or a client that collected none. */
function carriesContext(session: Session): boolean {
  return !!session.context && Object.keys(session.context).length > 0;
}
