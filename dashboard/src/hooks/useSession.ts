import { useState } from "react";
import { useKeyedFetch } from "./useKeyedFetch";
import { fetchSession } from "@/lib/api";
import type { SessionDetail } from "@/lib/types";
import { attachmentsCache, fullHistoryLoaded, mergeSessionEvents } from "./useSessionEvents";

// The last read of each session, which a view that shows it again starts
// from.
// Each entry records the revalidation revision it was fetched under, so
// a caller that bumps ``revalidationKey`` past it gets a fresh fetch,
// and the latest opening, by any caller, when it started: it answers
// that opening and every earlier one (see ``refetchOnOpen``), so two
// callers showing one session share a read instead of each finding the
// other's too old.
interface SessionRead {
  detail: SessionDetail;
  revision: number;
  opening: number;
}
const sessionCache = new Map<string, SessionRead>();

/** The opening of every caller that does not refetch on open. */
const ANY_OPENING = 0;
let lastOpening = ANY_OPENING;

export interface SessionResult {
  data: SessionDetail | null;
  loading: boolean;
  error: string | null;
  /** ``data`` was read before the caller opened this session (only with
   *  ``refetchOnOpen``): its state may have changed since. */
  outdated?: boolean;
}

/**
 * Drop a session's cached detail so the next useSession() mount
 * performs a fresh fetch. Used by the drawer when the page-size pill
 * changes: a user asking for 50 newest events after having loaded 100
 * must not reuse the old detail. The run's events stay in
 * ``eventsCache``: the swimlane draws from them, and the refetch merges
 * into them by id.
 */
export function invalidateSessionCache(sessionId: string): void {
  sessionCache.delete(sessionId);
  attachmentsCache.delete(sessionId);
}

/**
 * Fetch session detail (metadata + events).
 * Caches results: the same session shown again does not re-fetch,
 * unless the caller asks for it (``refetchOnOpen``).
 * Populates eventsCache from the fetch response.
 *
 * ``eventsLimit`` is the pagination cap the drawer passes through
 * as ``?events_limit=N``. Callers without pagination (Fleet-side
 * swimlane) omit the arg and get the full history.
 *
 * ``revalidationKey`` is an optional opaque value
 * the caller bumps to force a fresh fetch — useful when an external
 * signal (e.g., the fleet WebSocket's ``mcp_server_attached``
 * event) tells the drawer that ``sessions.context`` has changed
 * server-side. Bumping the key invalidates the cache for this
 * session id and triggers a fetch on the next render.
 *
 * ``refetchOnOpen`` reads the session again each time the caller opens
 * it (mounts with it or switches to it), for a caller that shows what
 * changes while it is not looking, such as the session's state. The
 * last read is returned meanwhile, marked ``outdated``.
 */
export function useSession(
  sessionId: string | null,
  eventsLimit?: number,
  revalidationKey?: number,
  refetchOnOpen = false,
): SessionResult {
  // One number per opening, unique across callers. Adjusted during
  // render, so the render that switches sessions already asks anew.
  const [opened, setOpened] = useState(() => ({ sessionId, number: ++lastOpening }));
  if (sessionId !== opened.sessionId) setOpened({ sessionId, number: ++lastOpening });
  const opening = refetchOnOpen ? opened.number : ANY_OPENING;
  // revalidationKey 0 / undefined is the initial-mount sentinel; only a
  // positive value asks for data newer than the cached entry.
  const revision = revalidationKey && revalidationKey > 0 ? revalidationKey : 0;
  const cached = sessionId ? sessionCache.get(sessionId) : undefined;
  const cacheFresh =
    cached !== undefined &&
    cached.revision >= revision &&
    cached.opening >= opening;

  const { data, dataKey, loading, error } = useKeyedFetch<SessionRead>(
    sessionId && !cacheFresh ? `${sessionId}|${eventsLimit}|${revision}|${opening}` : null,
    async (signal) => {
      const latestOpening = lastOpening;
      const detail = await fetchSession(sessionId ?? "", eventsLimit);
      const read = { detail, revision, opening: latestOpening };
      // A superseded request (session, page size or revision changed
      // while it was in flight) must not overwrite the caches with an
      // answer to a question nobody is asking any more.
      if (sessionId && !signal.aborted) {
        sessionCache.set(sessionId, read);
        // Without a cap, or short of it, the fetch is the run's whole
        // history; a capped fetch that filled its cap is only its newest
        // events, which say nothing about the run's original start.
        const events = detail.events ?? [];
        if (eventsLimit === undefined || events.length < eventsLimit) {
          fullHistoryLoaded.add(sessionId);
        }
        // Merge into eventsCache so the swimlane and the drawer share
        // the same data. Merge, never replace: the cache may hold
        // events this fetch does not (older ones a window load or
        // "Show older" brought in, live ones newer than the fetch).
        mergeSessionEvents(sessionId, events);
        // Mirror attachments into the shared cache so the swimlane's
        // AggregatedSessionEvents can colour a re-attachment's
        // session_start circle amber without its own round-trip.
        // Always set (including empty array) so callers can tell
        // "not fetched" from "fetched with no attachments".
        attachmentsCache.set(sessionId, detail.attachments ?? []);
      }
      return read;
    },
  );

  if (!sessionId) return { data: null, loading: false, error: null };
  // While this session is (re)fetching, show its own last data: the
  // fetched result only if it belongs to this session, else the stale
  // cache entry (a revision bump leaves it in place), else nothing.
  // Never another session's data.
  const fetchedForThisSession =
    data !== undefined && dataKey?.startsWith(`${sessionId}|`) ? data : undefined;
  const shown = cacheFresh ? cached : (fetchedForThisSession ?? cached);
  return {
    data: shown?.detail ?? null,
    outdated: shown !== undefined && shown.opening < opening,
    loading: cacheFresh ? false : loading,
    error:
      cacheFresh || error === null
        ? null
        : error instanceof Error
          ? error.message
          : String(error),
  };
}
