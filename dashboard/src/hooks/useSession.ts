import { useState } from "react";
import { useKeyedFetch } from "./useKeyedFetch";
import { fetchSession } from "@/lib/api";
import type { SessionDetail } from "@/lib/types";
import { attachmentsCache, fullHistoryLoaded, mergeSessionEvents } from "./useSessionEvents";

// The last read of each session at each page size, which a view that shows
// it again starts from. A page size has a read of its own, so a caller on
// 100 events is never given the page of one on 50; what does not depend on
// the page (the session's state) is shown from the newest read of any.
// Each entry records the latest ask, by any caller, when it started. An
// ask is one caller wanting data no older than now: it opened the
// session (see ``refetchOnOpen``) or bumped its ``revalidationKey``. A
// read answers that ask and every earlier one, so two callers showing
// one session share a read instead of each finding the other's too old,
// and neither takes a read that started before its own ask, however
// often the other has bumped its key.
interface SessionRead {
  detail: SessionDetail;
  ask: number;
  /** Its number in the order the reads started. Two reads can answer the
   *  same ask: a new page size starts one without asking anew. */
  started: number;
}
/** ``dropped``: still the newest read to show, but no longer an answer to
 *  any ask (see ``invalidateSessionCache``). */
type CachedRead = SessionRead & { dropped?: boolean };
/** A caller's ``eventsLimit``; undefined for the whole history. */
type PageSize = number | undefined;
const sessionCache = new Map<string, Map<PageSize, CachedRead>>();
let lastStarted = 0;

/** The read of the two that started later. */
function newerRead<Read extends SessionRead>(
  a: Read | undefined,
  b: Read | undefined,
): Read | undefined {
  if (!a || !b) return a ?? b;
  return a.started > b.started ? a : b;
}

/** The session's read that started last, at any page size. */
function newestRead(sessionId: string): CachedRead | undefined {
  return [...(sessionCache.get(sessionId)?.values() ?? [])].reduce<CachedRead | undefined>(newerRead, undefined);
}

/** The ask any read answers: a caller that neither refetches on open nor
 *  has bumped its key. */
const ANY_READ = 0;
let lastAsk = ANY_READ;

export interface SessionResult {
  data: SessionDetail | null;
  loading: boolean;
  error: string | null;
  /** ``data`` was read before the caller opened this session (only with
   *  ``refetchOnOpen``): its state may have changed since. */
  outdated?: boolean;
}

/**
 * Drop a session's cached reads so every useSession() of it performs a
 * fresh fetch. Used by the drawer when the page-size pill changes: a
 * user who goes back to 50 newest events must not get the page read when
 * the drawer was last on 50. The dropped detail is still shown until the new
 * one arrives: another drawer may have read it after this one's own, and
 * going back to that would show a run that ended as active again. The
 * run's events stay in ``eventsCache``: the swimlane draws from them,
 * and the refetch merges into them by id.
 */
export function invalidateSessionCache(sessionId: string): void {
  const reads = sessionCache.get(sessionId);
  reads?.forEach((read, pageSize) => reads.set(pageSize, { ...read, dropped: true }));
  attachmentsCache.delete(sessionId);
}

/**
 * Fetch session detail (metadata + events).
 * Caches results: the same session shown again does not re-fetch,
 * unless the caller asks for it (``refetchOnOpen``).
 * Populates eventsCache from the fetch response.
 *
 * ``eventsLimit`` is the pagination cap the drawer passes through
 * as ``?events_limit=N``, and only a read of that size answers it. A
 * caller without one reads the run's own fields, not its events: the
 * newest read of any size answers it, and it fetches the full history
 * when there is none.
 *
 * ``revalidationKey`` is an optional opaque value
 * the caller changes to force a fresh fetch — useful when an external
 * signal (e.g., the fleet WebSocket's ``mcp_server_attached``
 * event) tells the drawer that ``sessions.context`` has changed
 * server-side. Only a change of the caller's own key while it shows the
 * session asks: the value it mounts with does not, and keys of two
 * callers are never compared.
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
  // Numbered across callers. Adjusted during render, so the render that
  // switches sessions or bumps the key already asks anew.
  const [asked, setAsked] = useState(() => {
    const opening = refetchOnOpen ? ++lastAsk : ANY_READ;
    return { sessionId, revalidationKey, opening, latest: opening };
  });
  if (sessionId !== asked.sessionId) {
    const opening = refetchOnOpen ? ++lastAsk : ANY_READ;
    setAsked({ sessionId, revalidationKey, opening, latest: opening });
  } else if (revalidationKey !== asked.revalidationKey) {
    setAsked({ ...asked, revalidationKey, latest: ++lastAsk });
  }
  const newest = sessionId ? newestRead(sessionId) : undefined;
  const own =
    sessionId && eventsLimit !== undefined ? sessionCache.get(sessionId)?.get(eventsLimit) : newest;
  const cacheFresh = own !== undefined && !own.dropped && own.ask >= asked.latest;

  const { data, dataKey, loading, error } = useKeyedFetch<SessionRead>(
    sessionId && !cacheFresh ? `${sessionId}|${eventsLimit}|${asked.latest}` : null,
    async (signal) => {
      const start = { ask: lastAsk, started: ++lastStarted };
      const detail = await fetchSession(sessionId ?? "", eventsLimit);
      const read = { detail, ...start };
      // A superseded request (session, page size or key changed
      // while it was in flight) must not overwrite the caches with an
      // answer to a question nobody is asking any more.
      if (sessionId && !signal.aborted) {
        // Nor does a slow read replace another caller's that started
        // after it. The events are merged either way.
        const newestBefore = newestRead(sessionId);
        const reads = sessionCache.get(sessionId) ?? new Map<PageSize, CachedRead>();
        sessionCache.set(sessionId, reads);
        if (newerRead(reads.get(eventsLimit), read) === read) reads.set(eventsLimit, read);
        if (newerRead(newestBefore, read) === read) {
          // Mirror attachments into the shared cache so the swimlane's
          // AggregatedSessionEvents can colour a re-attachment's
          // session_start circle amber without its own round-trip.
          // Always set (including empty array) so callers can tell
          // "not fetched" from "fetched with no attachments".
          attachmentsCache.set(sessionId, detail.attachments ?? []);
        }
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
      }
      return read;
    },
  );

  if (!sessionId) return { data: null, loading: false, error: null };
  // Show the session's newest read: this caller's last, if it was of this
  // session, or the cache's, which another caller may have read since, at
  // another page size too (a key bump or a new page size leaves it in
  // place), else nothing. Never another session's data.
  const fetchedForThisSession =
    data !== undefined && dataKey?.startsWith(`${sessionId}|`) ? data : undefined;
  const shown = newerRead<SessionRead>(fetchedForThisSession, newest);
  return {
    data: shown?.detail ?? null,
    outdated: shown !== undefined && shown.ask < asked.opening,
    loading: cacheFresh ? false : loading,
    error:
      cacheFresh || error === null
        ? null
        : error instanceof Error
          ? error.message
          : String(error),
  };
}
