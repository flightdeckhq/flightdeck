import { useEffect, useRef } from "react";
import { openLiveBatches } from "@/lib/live-batch";

/** First reconnect delay; doubles on each failed attempt and starts
 *  over after a successful open. */
export const INITIAL_BACKOFF_MS = 1000;
/** Ceiling for the reconnect delay. */
const MAX_BACKOFF_MS = 30_000;

/**
 * WebSocket hook with native exponential backoff reconnect.
 * No external dependencies -- reconnect logic is built in.
 *
 * Passing ``url = null`` opts out of the WS subscription entirely
 * — the hook becomes a no-op. Used by ``useFleet`` under E2E when
 * the keep-alive WS disable flag is set so periodic fixture-
 * refresh events from the test harness don't perturb
 * IntersectionObserver virtualization or sidebar pagination
 * under parallel-worker load.
 *
 * ``onMessages`` gets the messages in batches, in the order they arrived
 * (``lib/live-batch.ts``). What is waiting when the socket is lost comes
 * with its batch, and what is waiting on unmount at once.
 *
 * ``onMessages`` is captured into a ref so a parent that passes a
 * fresh closure on every render does not retrigger connect /
 * reconnect. The handler ref always points at the latest closure
 * so the WS sees current state without forcing a reconnect.
 *
 * ``onReconnect`` runs when a socket opens after an earlier one was
 * lost, never on the first open. Whatever the server broadcast while
 * the stream was down is gone, so the caller refetches what it shows.
 *
 * ``onFirstOpen`` runs when the first socket opens, however many
 * attempts failed before it, and never again: whatever was stored
 * before that moment was not broadcast to this page.
 */
export function useWebSocket(
  url: string | null,
  onMessages: (messages: string[]) => void,
  onReconnect?: () => void,
  onFirstOpen?: () => void,
) {
  const handlerRef = useRef(onMessages);
  const reconnectRef = useRef(onReconnect);
  const firstOpenRef = useRef(onFirstOpen);

  // Keep the handler refs in sync without triggering connect.
  useEffect(() => {
    handlerRef.current = onMessages;
    reconnectRef.current = onReconnect;
    firstOpenRef.current = onFirstOpen;
  }, [onMessages, onReconnect, onFirstOpen]);

  // One connection loop per url. ``active`` is cleared on unmount or
  // url change so a socket closing during teardown does not schedule
  // a reconnect, and a pending reconnect timer is cancelled.
  useEffect(() => {
    if (url == null) return;
    let active = true;
    let ws: WebSocket | null = null;
    let backoff = INITIAL_BACKOFF_MS;
    let reconnectTimer: number | undefined;
    // Whether a socket of this loop has opened before: the next open
    // is then a reconnect.
    let openedBefore = false;
    const batches = openLiveBatches((messages) => handlerRef.current(messages));

    const connect = () => {
      if (!active) return;
      const socket = new WebSocket(url);
      ws = socket;

      socket.onopen = () => {
        backoff = INITIAL_BACKOFF_MS; // reset on successful connect
        const notify = openedBefore ? reconnectRef.current : firstOpenRef.current;
        openedBefore = true;
        notify?.();
      };

      socket.onmessage = (event: MessageEvent) => {
        batches.receive(event.data as string);
      };

      socket.onclose = () => {
        if (!active) return;
        const delay = backoff;
        backoff = Math.min(delay * 2, MAX_BACKOFF_MS);
        reconnectTimer = window.setTimeout(connect, delay);
      };

      socket.onerror = () => {
        socket.close();
      };
    };

    connect();

    return () => {
      active = false;
      window.clearTimeout(reconnectTimer);
      ws?.close();
      batches.end();
    };
  }, [url]);
}
