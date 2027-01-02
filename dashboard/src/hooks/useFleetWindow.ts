import { useCallback, useState } from "react";
import { useFleetStore } from "@/store/fleet";
import type { TimeRange } from "@/lib/constants";
import type { AgentEvent } from "@/lib/types";
import { useFleet } from "./useFleet";
import { useHistoricalEvents } from "./useHistoricalEvents";

/**
 * The Fleet page's live roster and the selected window's events. The
 * window is loaded again when the live stream first opens (events
 * stored between the load and the open reach the page no other way)
 * and after every reconnect. The first open counts here, not in the
 * store's ``resyncSeq``, which also refetches an open run drawer and
 * goes with a refetch of the roster. Both counts only grow, so a change
 * of either gives a new reload key.
 */
export function useFleetWindow(timeRange: TimeRange, onEvents: (events: AgentEvent[]) => void) {
  const [firstOpens, setFirstOpens] = useState(0);
  const noteFirstOpen = useCallback(() => setFirstOpens((n) => n + 1), []);
  const fleet = useFleet(onEvents, noteFirstOpen);
  const resyncSeq = useFleetStore((s) => s.resyncSeq);
  const { events } = useHistoricalEvents(timeRange, resyncSeq + firstOpens);
  return { ...fleet, windowEvents: events };
}
