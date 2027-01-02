import { useCallback, useEffect, useRef, useState } from "react";
import { type AgentFamiliesParams, fetchAgentFamilies } from "@/lib/api";
import { type AgentListing, listingOf, mergeListing } from "@/lib/agent-listing";
import type { AgentFamiliesResponse, FleetUpdate, SessionState } from "@/lib/types";
import { useFleetStore } from "@/store/fleet";

/** How long after a live change that concerns the list it is asked for
 *  again. A fleet starts agents in bursts (a parent and its sub-agents,
 *  a deployment), and one request answers for all of a burst. */
export const LIST_SETTLE_MS = 300;

/** The least time between two such requests. The list is decided over the
 *  whole fleet, so on a fleet that changes all the time the page asks a
 *  few times a minute, not once per change; the rows themselves follow
 *  the live stream at once. */
export const LIST_REFRESH_MS = 5000;

/** The Agents page, as a holder of agents in the fleet store. */
const HOLDER = "agents-page";

/** Ask for a page of the listing. ``since`` holds the newest live update
 *  of each run that arrived while the request was out: the answer may
 *  predate it. */
async function askFamilies(
  params: AgentFamiliesParams,
  signal: AbortSignal,
): Promise<{ answer: AgentFamiliesResponse; since: FleetUpdate[] }> {
  const since = new Map<string, FleetUpdate>();
  const stop = useFleetStore.subscribe(({ lastUpdate }, before) => {
    if (!lastUpdate || lastUpdate === before.lastUpdate) return;
    since.delete(lastUpdate.session.session_id);
    since.set(lastUpdate.session.session_id, lastUpdate);
  });
  try {
    const answer = await fetchAgentFamilies(params, signal);
    signal.throwIfAborted();
    return { answer, since: [...since.values()] };
  } finally {
    stop();
  }
}

/** Whether a live update may change which agents the list holds, their
 *  order or the numbers beside them: an agent changed its state, on screen
 *  or not, or a run of an agent that is not on screen started. Every other
 *  update only changes what a row shows, and the store patches the row.
 *  Read before the store has. ``listing`` is null while there is none for
 *  the question asked. ``reported`` holds the last state the stream gave
 *  for each agent, for those the store has no row of; one it does not hold
 *  either may have been in any state, so its first update counts. */
function changesList(
  update: FleetUpdate,
  listing: AgentListing | null,
  reported: ReadonlyMap<string, SessionState>,
): boolean {
  const agentId = update.session.agent_id;
  if (!agentId) return false;
  const known =
    useFleetStore.getState().agents.find((a) => a.agent_id === agentId)?.state ?? reported.get(agentId);
  if (update.agent_state && update.agent_state !== known) return true;
  return (
    update.type === "session_start" &&
    !listing?.rows.some((row) => row.agent.agent_id === agentId)
  );
}

/** An offset that names the page on screen: the place of its middle row.
 *  Agents that started since have moved the pages along, and the first row
 *  may be the last of the page before by now. */
function placeOf({ offset, rows }: AgentListing): number {
  return offset + Math.floor(rows.length / 2);
}

interface Answered {
  listing: AgentListing | null;
  /** The question the last answer, or failure, was to. */
  to: AgentFamiliesParams | null;
  error: string | null;
  outdated: boolean;
}

/**
 * The page of the agents listing that ``params`` asks for, kept up to
 * date. ``params`` must keep its identity for as long as the question is
 * the same.
 *
 * The rows' agents are held in the fleet store, so read them there: its
 * live updates reach them. The list itself is asked for again, quietly,
 * after a live change that concerns it and after the live stream
 * reconnected, and then merged so that no row moves (``mergeListing``).
 * ``outdated`` says that the server would now show other rows, or another
 * order; ``update`` shows that.
 */
export function useAgentFamilies(params: AgentFamiliesParams): {
  listing: AgentListing | null;
  loading: boolean;
  error: string | null;
  outdated: boolean;
  update: () => void;
} {
  const holdAgents = useFleetStore((s) => s.holdAgents);
  // While the page's stream is opening an answer could miss what is
  // stored before it opens; the open then asks.
  const opening = useFleetStore((s) => s.liveStream === "opening");
  const [answered, setAnswered] = useState<Answered>({
    listing: null,
    to: null,
    error: null,
    outdated: false,
  });
  // The same question asked anew, for the page at ``offset``.
  const [anew, setAnew] = useState<{ params: AgentFamiliesParams; offset?: number } | null>(null);
  const listing = useRef<AgentListing | null>(null);
  const reported = useRef(new Map<string, SessionState>());

  const show = useCallback(
    (next: AgentListing, since: FleetUpdate[], state: Omit<Answered, "listing">) => {
      listing.current = next;
      holdAgents(HOLDER, [...next.rows.map((row) => row.agent), ...next.relatives], since);
      setAnswered({ ...state, listing: next });
    },
    [holdAgents],
  );

  useEffect(() => {
    // Read from the store as well: the page's first effects run with the
    // stream already opening, which their render has not seen yet.
    if (opening || useFleetStore.getState().liveStream === "opening") return;
    const asked = anew?.params === params ? { ...params, offset: anew.offset } : params;
    const controller = new AbortController();
    // One request at a time: the question itself, then the quiet ones for
    // it. Until the question is answered, ``listing`` is another one's.
    let answeredOnce = false;
    let asking = true;
    let again = false;
    let timer: number | undefined;
    let lastAsked = Number.NEGATIVE_INFINITY;
    const refreshSoon = () => {
      if (asking) again = true;
      if (asking || timer !== undefined) return;
      const wait = Math.max(LIST_SETTLE_MS, lastAsked + LIST_REFRESH_MS - performance.now());
      timer = window.setTimeout(() => {
        timer = undefined;
        // After a failure the question is still open: ask it anew.
        if (answeredOnce) refresh();
        else setAnew({ params, offset: asked.offset });
      }, wait);
    };
    const settled = () => {
      asking = false;
      if (again && !controller.signal.aborted) refreshSoon();
      again = false;
    };
    const refresh = () => {
      const shown = listing.current;
      if (!shown) return;
      asking = true;
      lastAsked = performance.now();
      askFamilies({ ...params, offset: placeOf(shown) }, controller.signal)
        .then(({ answer, since }) => {
          // The store's rows of the agents that stay are newer than the
          // ones they came with.
          const now = new Map(useFleetStore.getState().agents.map((a) => [a.agent_id, a]));
          const rows = shown.rows.map((row) => ({
            ...row,
            agent: now.get(row.agent.agent_id) ?? row.agent,
          }));
          const merged = mergeListing({ ...shown, rows }, listingOf(answer));
          show(merged.listing, since, { to: params, error: null, outdated: merged.outdated });
        })
        // Aborted, or failed: the rows stay, and the next change asks.
        .catch(() => {})
        .finally(settled);
    };

    askFamilies(asked, controller.signal)
      .then(({ answer, since }) => {
        answeredOnce = true;
        show(listingOf(answer), since, { to: params, error: null, outdated: false });
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setAnswered((prev) => ({ ...prev, to: params, error: (err as Error).message }));
      })
      .finally(settled);

    const stop = useFleetStore.subscribe((state, before) => {
      const caughtUp =
        state.resyncSeq !== before.resyncSeq ||
        (before.liveStream === "late" && state.liveStream === "open");
      // What the stream reported before it was lost may be out of date.
      if (caughtUp) reported.current.clear();
      const update = state.lastUpdate !== before.lastUpdate ? state.lastUpdate : null;
      if (
        caughtUp ||
        (update && changesList(update, answeredOnce ? listing.current : null, reported.current))
      ) {
        refreshSoon();
      }
      if (update?.agent_state && update.session.agent_id) {
        reported.current.set(update.session.agent_id, update.agent_state);
      }
    });
    return () => {
      stop();
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [params, anew, opening, show]);

  // The agents are let go when the page is left.
  useEffect(() => () => holdAgents(HOLDER, []), [holdAgents]);

  return {
    listing: answered.listing,
    loading: answered.to !== params,
    error: answered.error,
    outdated: answered.outdated,
    update: useCallback(() => {
      if (listing.current) setAnew({ params, offset: placeOf(listing.current) });
    }, [params]),
  };
}

/** The agent open in the agent drawer, as a holder. */
const DRAWER_HOLDER = "agents-page-drawer";

/**
 * Keep the agent the drawer is open on in the fleet store, where the
 * drawer looks it up, with its family: a link can name an agent that is
 * not on the page shown, and the user can turn the page with the drawer
 * open.
 */
export function useDrawerAgent(agentId: string | null): void {
  const holdAgents = useFleetStore((s) => s.holdAgents);
  useEffect(() => {
    if (!agentId) return;
    const controller = new AbortController();
    askFamilies({ agentIds: [agentId] }, controller.signal).then(
      ({ answer, since }) => holdAgents(DRAWER_HOLDER, [...answer.agents, ...answer.relatives], since),
      () => {
        // The drawer stays closed, as for an id that names no agent.
      },
    );
    return () => {
      controller.abort();
      holdAgents(DRAWER_HOLDER, []);
    };
  }, [agentId, holdAgents]);
}
