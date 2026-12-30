import { useEffect, useMemo, useSyncExternalStore } from "react";
import { fetchAgentSummary } from "@/lib/api";
import { isErrorEvent } from "@/lib/events";
import type {
  AgentEvent,
  AgentSummaryBucket,
  AgentSummaryPeriod,
  AgentSummaryResponse,
} from "@/lib/types";
import { useFleetStore } from "@/store/fleet";

/**
 * Module-level cache of agent-summary responses keyed by
 * `agent_id|period|bucket`. The fetch in flight is also tracked per
 * key so concurrent mounts (e.g. the table + the modal opening on the
 * same agent) issue only one HTTP request.
 *
 * The cache is an external store: a fetch landing or a fleet-store
 * WebSocket event patching a cached entry (`patchAgentSummary`,
 * applied once per event by a single module-level subscription) bumps
 * `cacheVersion` and notifies the hooks, which re-read the cache through
 * `useSyncExternalStore`.
 *
 * The cache outlives the page, and the live stream that patches it does
 * not. `settledKeys` holds the entries that need no fetch: fetched since
 * the stream last opened, reconnected or closed, and overtaken by no
 * event on their way. Any other entry is shown as it is, and fetched
 * again.
 */
const agentSummaryCache = new Map<string, AgentSummaryResponse>();
const agentSummaryInflight = new Map<string, SummaryFetch>();
const settledKeys = new Set<string>();
/** The entries whose answer an event overtook, each until its agent has
 *  paused and it is fetched once more. */
const awaitingPause = new Map<string, { timer: number; followUps: number }>();

interface SummaryFetch {
  /** Since the request was sent, an event of the agent arrived that the
   *  answer may lack, or the stream that would have brought one opened,
   *  reconnected or closed. */
  overtaken: boolean;
}

/** How long an agent must have sent nothing that changes its summary
 *  before an answer such an event overtook is fetched again. A summary
 *  takes some tens of milliseconds, so a fetch after a second's silence
 *  is rarely overtaken as well; and an agent's calls are seconds apart,
 *  so the figure is right a second or two later. */
export const AGENT_PAUSE_MS = 1000;

let cacheVersion = 0;
const cacheListeners = new Set<() => void>();
/** The cache keys on screen, with how many mounted hooks show each. A
 *  hook with an empty agent id (the closed per-agent modal, which every
 *  page mounts) listens but shows none. */
const shownKeys = new Map<string, number>();
let fleetUnsubscribe: (() => void) | null = null;

function notifyCacheChanged(): void {
  cacheVersion += 1;
  for (const listener of cacheListeners) listener();
}

function getCacheVersion(): number {
  return cacheVersion;
}

/** Subscribes to cache changes. The first subscriber also starts the
 *  single fleet-store subscription that applies each WebSocket event
 *  to the cache exactly once, however many hooks show that agent, and
 *  that renews the shown summaries once the page's live stream has
 *  opened and after it reconnected. */
function subscribeToCache(listener: () => void): () => void {
  cacheListeners.add(listener);
  if (fleetUnsubscribe === null) {
    fleetUnsubscribe = useFleetStore.subscribe((state, prev) => {
      const resynced = state.resyncSeq !== prev.resyncSeq;
      if (resynced || state.liveStream !== prev.liveStream) {
        outdateSummaries();
        // "none": the page that shows them is being left.
        if (resynced || state.liveStream !== "none") renewShownSummaries();
      }
      const event = state.lastEvent;
      if (!event || event === prev.lastEvent) return;
      const change = summaryChangeOf(event);
      const agentId = change && agentIdOfLiveEvent(state, event);
      if (!agentId) return;
      noteOvertaken(agentId);
      if (patchAgentSummary(agentId, change)) notifyCacheChanged();
    });
  }
  return () => {
    cacheListeners.delete(listener);
  };
}

/** Count ``keys`` as shown until the returned function is called. */
function showKeys(keys: string[]): () => void {
  for (const key of keys) shownKeys.set(key, (shownKeys.get(key) ?? 0) + 1);
  return () => {
    for (const key of keys) {
      const left = (shownKeys.get(key) ?? 0) - 1;
      if (left > 0) shownKeys.set(key, left);
      else shownKeys.delete(key);
    }
  };
}

/**
 * The agent a live event belongs to: the `agent_id` of the session the
 * broadcast carried with it, else the fleet row that holds the event's
 * run (rows are keyed by agent id). Null when neither knows it; the
 * patch is then skipped and the next fetch of the summary has the event.
 * The event's own `flavor` is a label, not an agent id, and is not used.
 */
function agentIdOfLiveEvent(
  state: ReturnType<typeof useFleetStore.getState>,
  event: AgentEvent,
): string | null {
  if (state.lastEventAgentId) return state.lastEventAgentId;
  for (const row of state.flavors) {
    if (row.sessions.some((s) => s.session_id === event.session_id)) {
      return row.flavor;
    }
  }
  return null;
}

interface SummaryOpts {
  period: AgentSummaryPeriod;
  bucket: AgentSummaryBucket;
}

function cacheKey(
  agentId: string,
  period: AgentSummaryPeriod,
  bucket: AgentSummaryBucket,
): string {
  return `${agentId}|${period}|${bucket}`;
}

function agentIdOfKey(key: string): string {
  return key.slice(0, key.indexOf("|"));
}

/**
 * Ensure the summary of ``key`` is settled, on its way, or about to be
 * fetched again. Shared by both the single-agent and the bulk hooks so a
 * tuple is fetched at most once regardless of how many components
 * subscribe.
 */
function ensureAgentSummary(key: string): void {
  if (settledKeys.has(key) || agentSummaryInflight.has(key) || awaitingPause.has(key)) return;
  startFetch(key);
}

/**
 * Fetch a summary into the cache. A later fetch of the same key wins
 * over one still in flight, whichever lands first. ``followUps`` counts
 * the fetches in a row that an event overtook.
 *
 * Nothing is asked for while the page's live stream is opening: what is
 * stored between the answer and the open would be in neither. The open
 * then asks for every summary on screen.
 *
 * A failed fetch leaves the entry as it was until the next open or
 * reconnect: the table's hook runs again at every live event, and would
 * ask a failing server each time. With no entry yet the next run retries.
 */
function startFetch(key: string, followUps = 0): void {
  if (useFleetStore.getState().liveStream === "opening") return;
  const [agentId, period, bucket] = key.split("|") as [string, AgentSummaryPeriod, AgentSummaryBucket];
  window.clearTimeout(awaitingPause.get(key)?.timer);
  awaitingPause.delete(key);
  const request: SummaryFetch = { overtaken: false };
  agentSummaryInflight.set(key, request);
  const land = (resp: AgentSummaryResponse | null) => {
    if (agentSummaryInflight.get(key) !== request) return;
    agentSummaryInflight.delete(key);
    if (resp) agentSummaryCache.set(key, resp);
    if (resp && request.overtaken) awaitPause(key, followUps);
    else if (agentSummaryCache.has(key)) settledKeys.add(key);
    notifyCacheChanged();
  };
  fetchAgentSummary(agentId, { period, bucket }).then(land, () => land(null));
}

/**
 * Fetch the summary of ``key`` once more when its agent has paused; each
 * event until then starts the wait again. The answer cannot tell whether
 * it has an event that arrived while it was on its way, but a fetch sent
 * after the event arrived has it: events are broadcast once committed.
 * Each follow-up that is overtaken as well waits for twice the pause, so
 * an agent that sends without one, or at a steady pace, does not keep the
 * page fetching.
 */
function awaitPause(key: string, followUps: number): void {
  window.clearTimeout(awaitingPause.get(key)?.timer);
  const timer = window.setTimeout(() => {
    awaitingPause.delete(key);
    if (shownKeys.has(key)) startFetch(key, followUps + 1);
  }, AGENT_PAUSE_MS * 2 ** followUps);
  awaitingPause.set(key, { timer, followUps });
}

/** An event that changes the agent's summaries arrived. */
function noteOvertaken(agentId: string): void {
  for (const [key, request] of agentSummaryInflight) {
    if (agentIdOfKey(key) === agentId) request.overtaken = true;
  }
  for (const [key, { followUps }] of awaitingPause) {
    if (agentIdOfKey(key) === agentId) awaitPause(key, followUps);
  }
}

/** The page's live stream opened, reconnected or went with its page: the
 *  events broadcast while there was none were patched into no summary,
 *  so none is settled any more. */
function outdateSummaries(): void {
  settledKeys.clear();
  for (const request of agentSummaryInflight.values()) request.overtaken = true;
  for (const { timer } of awaitingPause.values()) window.clearTimeout(timer);
  awaitingPause.clear();
}

/**
 * Fetch the summaries on screen again. Each keeps what it shows until its
 * fetch lands, or fails. The others wait for the next mount that shows
 * one: a visit to the Agents page leaves a summary per agent behind, and
 * no other page should wait for those.
 */
function renewShownSummaries(): void {
  for (const key of shownKeys.keys()) startFetch(key);
}

/** What one event changes in its agent's summaries. */
interface SummaryChange {
  tokens: number;
  latencyMs: number | null;
  isError: boolean;
}

/**
 * What a live event changes in its agent's summaries, or null when it
 * changes nothing.
 *
 * Conservative: only the `tokens_total`, `latency_ms`, and
 * error-event (`isErrorEvent`: an `llm_error` or a failed `tool_call`)
 * paths produce non-trivial deltas
 * here; everything else (mcp_*, policy_*, directive_*) leaves the
 * KPI cells alone. This matches the backend `/v1/agents/:id/summary`
 * shape exactly so the in-place patch can never drift from a
 * fresh fetch: tokens count a post_call's and an embeddings call's
 * `tokens_total` and a failed stream's, which the worker stores as its
 * llm_error's `tokens_total` (an llm_error with no billed tokens has
 * none).
 */
function summaryChangeOf(event: AgentEvent): SummaryChange | null {
  const isPostCall = event.event_type === "post_call";
  // A failed tool_call counts as an error (isErrorEvent) but carries
  // no billed tokens; only an llm_error's tokens count.
  const isError = isErrorEvent(event);
  const countsTokens =
    isPostCall ||
    event.event_type === "llm_error" ||
    event.event_type === "embeddings";
  const tokens = countsTokens ? (event.tokens_total ?? 0) : 0;
  const latencyMs = isPostCall ? (event.latency_ms ?? null) : null;
  return tokens || latencyMs !== null || isError ? { tokens, latencyMs, isError } : null;
}

/**
 * Apply what a single WebSocket event changes to the cached summaries
 * for an agent. Patches the totals + the matching series bucket in place
 * (token/error/latency deltas) so the table row's KPI
 * cells reflect the live state without a re-fetch. Returns whether any
 * summary of the agent is cached.
 */
function patchAgentSummary(
  agentId: string,
  { tokens, latencyMs, isError }: SummaryChange,
): boolean {
  let mutated = false;
  // The summary endpoint buckets by `date_trunc(bucket,
  // occurred_at)`; for the live patch we always target the most
  // recent bucket (the agent's "right now" cell). A precise
  // implementation would parse the bucket cadence here; for the
  // 7d/day default the most-recent bucket IS today, and a fresh
  // page load on tomorrow's date refetches naturally.
  for (const [key, summary] of agentSummaryCache.entries()) {
    if (agentIdOfKey(key) !== agentId) continue;
    mutated = true;
    const last = summary.series[summary.series.length - 1];
    summary.totals.tokens += tokens;
    if (last) last.tokens += tokens;
    // Patch p95 conservatively: only increase, never decrease,
    // since a single new sample can shift the percentile up but
    // shouldn't lower it. A more precise per-bucket recompute
    // would require buffering the full sample set, which is out
    // of scope for the live-patch path.
    if (latencyMs !== null && latencyMs > summary.totals.latency_p95_ms) {
      summary.totals.latency_p95_ms = latencyMs;
      if (last) last.latency_p95_ms = latencyMs;
    }
    if (isError) {
      summary.totals.errors += 1;
      if (last) last.errors += 1;
    }
  }
  return mutated;
}

/**
 * Reads the per-agent summary for the requested period + bucket.
 * Fetches once per (agent_id, period, bucket) tuple and caches
 * module-level; subsequent mounts of the same tuple read straight
 * from the cache. The fleet store's `lastEvent` subscription
 * patches the cached totals in place when a WebSocket event lands
 * for a cached agent, and fetches the shown ones again when the
 * page's stream has opened and after it reconnected.
 *
 * Returns `{ summary, loading }` — `summary` is `null` while the
 * initial fetch is in flight. An empty `agentId` fetches nothing and
 * returns `{ summary: null, loading: false }`.
 */
export function useAgentSummary(
  agentId: string,
  opts: SummaryOpts,
): { summary: AgentSummaryResponse | null; loading: boolean } {
  const key = cacheKey(agentId, opts.period, opts.bucket);
  // Re-render whenever the cache changes (a fetch lands or a live
  // event patches an entry); the read below is then current.
  useSyncExternalStore(subscribeToCache, getCacheVersion);

  // Start the fetch for this tuple unless it is settled or in flight.
  // An empty id means "no agent selected" (the per-agent modal stays
  // mounted while closed); there is nothing to fetch.
  useEffect(() => {
    if (!agentId) return;
    ensureAgentSummary(key);
    return showKeys([key]);
  }, [agentId, key]);

  const summary = agentSummaryCache.get(key) ?? null;
  return {
    summary,
    loading: agentId !== "" && summary === null,
  };
}

/**
 * Bulk variant — subscribes to the summaries for every agent_id
 * in `agentIds` and returns a `Map<agent_id, AgentSummaryResponse>`
 * of whichever ones have landed. Used by the `/agents` table so
 * the KPI columns (tokens / latency / errors / cost) sort on real
 * values rather than the all-zero fallback.
 *
 * Each tuple is fetched at most once via the shared
 * `ensureAgentSummary` cache, so this hook and the per-row
 * `useAgentSummary` calls never double-fetch the same agent. The
 * returned map's identity changes whenever a new summary lands or
 * a WS event patches a cached entry, so a parent memoising on it
 * re-sorts naturally.
 */
export function useAgentSummaries(
  agentIds: string[],
  opts: SummaryOpts,
): Map<string, AgentSummaryResponse> {
  // Changes whenever the cache does; the returned-map memo keys on it.
  const version = useSyncExternalStore(subscribeToCache, getCacheVersion);
  // Destructure the opts fields so the effect / memo deps are the
  // stable primitive literals rather than the per-render `opts`
  // object identity (the caller passes `opts` as an inline
  // object — listing `opts` itself would thrash every render).
  const { period, bucket } = opts;

  // `agentIds` is a `useMemo`-derived stable reference in the
  // caller (`Agents.tsx` derives it from the filtered agent list),
  // so it sits directly in the effect dep arrays without
  // thrashing — it changes identity only when membership changes.
  useEffect(() => {
    const keys = agentIds.map((agentId) => cacheKey(agentId, period, bucket));
    for (const key of keys) ensureAgentSummary(key);
    return showKeys(keys);
  }, [agentIds, period, bucket]);

  // Rebuild the map only when the agent set, the period/bucket, or the
  // cache (via `version`) changes — cheap either way (a few dozen
  // Map.get calls) but the memo keeps the returned map's identity
  // stable across unrelated re-renders so the caller's sort memo
  // doesn't thrash.
  return useMemo(() => {
    const out = new Map<string, AgentSummaryResponse>();
    for (const agentId of agentIds) {
      const resp = agentSummaryCache.get(cacheKey(agentId, period, bucket));
      if (resp) out.set(agentId, resp);
    }
    return out;
    // ESLint flags `version` as unnecessary because the memo body never
    // reads it — but it is the load-bearing cache-change signal: the
    // module-level cache is patched in place, so the version bump is
    // the only thing that tells the memo to re-read it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentIds, period, bucket, version]);
}

export function __resetAgentSummaryCacheForTests(): void {
  outdateSummaries();
  agentSummaryCache.clear();
  agentSummaryInflight.clear();
}
