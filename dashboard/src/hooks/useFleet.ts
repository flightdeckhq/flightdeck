import { useEffect, useCallback, useLayoutEffect, useMemo, useRef } from "react";
import { useFleetStore } from "@/store/fleet";
import { INITIAL_BACKOFF_MS, useWebSocket } from "./useWebSocket";
import { wsAccessTokenQuery } from "@/lib/api";
import { isKeepaliveWsDisabled } from "@/lib/runtime-config";
import type { FleetUpdate, AgentEvent } from "@/lib/types";

// Read the localStorage flag ONCE at module import. Playwright
// writes the flag via its per-project storageState before the
// first page navigation, so the value is stable for the lifetime
// of the tab. Reading on every render would do a synchronous DOM
// access (cheap but not free) for a value that never changes.
const KEEPALIVE_WS_DISABLED = isKeepaliveWsDisabled();

/** How long after the live stream reconnects the page waits before
 *  refetching what it missed. A socket that opens and drops again (an
 *  API that is still restarting) reopens one backoff step later, since
 *  the backoff starts over after every open; at twice that step, each
 *  reopen restarts the wait and the burst costs one refetch, and the
 *  page still catches up two seconds after the stream is back. */
export const RESYNC_DELAY_MS = 2 * INITIAL_BACKOFF_MS;

/** How long a page's figures wait for its live stream to open before
 *  they are asked for without it. An open takes a few round trips, well
 *  under a second on a slow link, so after two seconds the stream is
 *  refused or held up, and figures that may miss an event are better
 *  than none. */
export const STREAM_OPEN_WAIT_MS = 2000;

// Browsers cannot attach an Authorization header to the WebSocket
// upgrade handshake, so the server accepts the bearer access token
// via ?token=. The token resolves at hook-mount time (not module-
// import time) so a localStorage override set by the operator is
// picked up; the previous module-level const captured the default
// at import and ignored every subsequent localStorage write.
const WS_BASE_URL =
  (import.meta.env.VITE_API_BASE_URL ?? "").replace(/^http/, "ws") +
  "/api/v1/stream";

/**
 * Load fleet state via REST, then keep it live via WebSocket.
 * The live updates arrive in batches, and the page renders once for each.
 * onEvents fires once per batch that brings events of runs the page shows,
 * with those events in the order they arrived.
 * onFirstOpen fires once, when the live stream first opens; the fleet
 * itself is refetched only after a reconnect.
 */
export function useFleet(onEvents?: (events: AgentEvent[]) => void, onFirstOpen?: () => void) {
  // Per-field selectors so a fleet-store mutation
  // that does not change one of the consumed fields skips this
  // hook's downstream consumers (and thus their re-render).
  const load = useFleetStore((s) => s.load);
  const applyUpdate = useFleetStore((s) => s.applyUpdate);
  const setLastEvent = useFleetStore((s) => s.setLastEvent);
  const setLastEvents = useFleetStore((s) => s.setLastEvents);
  const noteSessionChange = useFleetStore((s) => s.noteSessionChange);
  const setLiveStream = useFleetStore((s) => s.setLiveStream);
  const resync = useFleetStore((s) => s.resync);
  const flavors = useFleetStore((s) => s.flavors);
  const loading = useFleetStore((s) => s.loading);
  const error = useFleetStore((s) => s.error);

  useEffect(() => {
    void load();
  }, [load]);

  const handleMessages = useCallback(
    (messages: string[]) => {
      // Every update is applied, in order: the store's subscribers add up
      // what each one brings. All of it happens in one task, so React
      // renders once, with the newest state of every run.
      const events: AgentEvent[] = [];
      for (const data of messages) {
        try {
          const update = JSON.parse(data) as FleetUpdate;
          // A run the page does not show still matters to a run drawer
          // open on it, so its state is recorded before anything else.
          let shown = true;
          if (update.session) {
            noteSessionChange(update.session);
            shown = applyUpdate(update);
          }
          if (update.last_event && shown) {
            // Broadcast the event into the fleet store
            // so subscribers (SessionDrawer's mcp_server_attached
            // re-fetch trigger) react regardless of whether the
            // envelope carries a session diff. The event of a run the
            // page does not show (the reaper's close of a run it never
            // loaded) goes to neither the store nor the live feed. The
            // session's agent_id goes with it: the event names no agent.
            setLastEvent(update.last_event, update.session?.agent_id ?? null);
            events.push(update.last_event);
          }
        } catch {
          // Ignore malformed messages
        }
      }
      if (events.length === 0) return;
      setLastEvents(events);
      onEvents?.(events);
    },
    [applyUpdate, noteSessionChange, setLastEvent, setLastEvents, onEvents]
  );

  // Broadcasts sent while the stream was down are gone: once it is
  // back, refetch the fleet as the first load does (and let open views
  // holding their own fetch refetch), at most once per reconnect burst.
  const resyncTimer = useRef<number | undefined>(undefined);
  const handleReconnect = useCallback(() => {
    window.clearTimeout(resyncTimer.current);
    resyncTimer.current = window.setTimeout(resync, RESYNC_DELAY_MS);
  }, [resync]);
  useEffect(() => () => window.clearTimeout(resyncTimer.current), []);

  // useMemo so the URL string is stable across renders (the
  // useWebSocket hook compares the URL by reference to decide
  // whether to reconnect). Recomputed only when the underlying
  // localStorage token changes between mounts — which is the
  // intended invalidation path.
  //
  // Keep-alive WS disable flag: when E2E suites set the
  // ``flightdeck-disable-keepalive-ws`` localStorage flag, the WS
  // subscription is skipped entirely. The dashboard renders its
  // initial state from the REST ``/v1/fleet`` + ``/v1/sessions``
  // fetches and stays static for the rest of the page session.
  // This prevents periodic fixture-refresh events from the test
  // harness's keep-alive watchdog (Playwright globalSetup) from
  // perturbing IntersectionObserver virtualization and sidebar
  // pagination under parallel-worker load. Production never sets
  // the flag.
  const wsUrl = useMemo(
    () =>
      KEEPALIVE_WS_DISABLED
        ? null
        : `${WS_BASE_URL}?${wsAccessTokenQuery()}`,
    [],
  );
  // A layout effect: the rows' own effects, which run before this
  // component's but after every layout effect, must already find the
  // stream on its way.
  useLayoutEffect(() => {
    if (wsUrl === null) return;
    setLiveStream("opening");
    const timer = window.setTimeout(() => {
      if (useFleetStore.getState().liveStream === "opening") setLiveStream("late");
    }, STREAM_OPEN_WAIT_MS);
    return () => {
      window.clearTimeout(timer);
      setLiveStream("none");
    };
  }, [wsUrl, setLiveStream]);
  const handleFirstOpen = useCallback(() => {
    setLiveStream("open");
    onFirstOpen?.();
  }, [setLiveStream, onFirstOpen]);
  useWebSocket(wsUrl, handleMessages, handleReconnect, handleFirstOpen);

  return { flavors, loading, error };
}
