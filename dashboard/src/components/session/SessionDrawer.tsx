import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState, useMemo } from "react";
import { motion, AnimatePresence } from "motion/react";
import { X, FileText } from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/TruncatedText";
import { useKeyedFetch } from "@/hooks/useKeyedFetch";
import { invalidateSessionCache, useSession } from "@/hooks/useSession";
import { useFleetStore, type SessionChange } from "@/store/fleet";
import {
  CLIENT_TYPE_LABEL,
  ClientType,
  frameworkVersion,
  isOtlpSession,
  OBSERVE_ONLY_NOTE,
  OTLP_SOURCE_DESCRIPTION,
  OTLP_SOURCE_LABEL,
  otlpFrameworkName,
  otlpFrameworkSourceDescription,
  TELEMETRY_OTLP,
} from "@/lib/agent-identity";
import { DirectiveCard } from "@/components/directives/DirectiveCard";
import { Button } from "@/components/ui/button";
import { TokenUsageBar } from "./TokenUsageBar";
import { EMBEDDINGS_EVENT_TYPE, PromptViewer } from "./PromptViewer";
import { NoEventContent, NoRunContent } from "./NoEventContent";
import { SignalPromptsPanel } from "./SignalContentViewer";
import { StopAgentControl } from "./StopAgentControl";
import { SubAgentsTab } from "./SubAgentsTab";
import { EnrichmentSummary } from "@/components/events/EnrichmentSummary";
import { SurroundingEventsList } from "@/components/events/SurroundingEventsList";
import { EventRow } from "./EventRow";
import { fetchBulkEvents, fetchOlderEvents, fetchSession, fetchSessions, resolveMCPPolicy } from "@/lib/api";
import {
  MCPServerDecisionText,
  type MCPServerDecision,
} from "@/components/policy/MCPServerDecisionText";
import { sessionRunsCustomDirectives } from "@/lib/directives";
import { ClaudeCodeLogo } from "@/components/ui/claude-code-logo";
import { CodingAgentBadge } from "@/components/ui/coding-agent-badge";
import { RelationshipPill } from "@/components/facets/RelationshipPill";
import { jsonText } from "@/lib/json-text";
import { getClaudeCodeVersion, isClaudeCodeSession } from "@/lib/models";
import {
  attachmentStartIds,
  endedInterrupted,
  getBadge,
  runStateLabel,
  truncateSessionId,
} from "@/lib/events";
import { oldestEvent } from "@/lib/event-order";
import { getProvider } from "@/lib/models";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { OSIcon } from "@/components/ui/OSIcon";
import {
  OrchestrationIcon,
  getOrchestrationLabel,
} from "@/components/ui/OrchestrationIcon";
import { SyntaxJson } from "@/components/ui/syntax-json";
import { DrawerErrorBoundary, ErrorBoundary, ErrorNotice } from "@/components/ui/error-boundary";
import { EventSummaryRows } from "@/components/fleet/EventDetailDrawer";
import { eventsCache, fullHistoryLoaded, mergeSessionEvents } from "@/hooks/useSessionEvents";
import type { AgentEvent, Session as SessionType } from "@/lib/types";

export type DrawerTab = "timeline" | "prompts" | "sub-agents" | "directives";

/**
 * What the run drawer's tab content shows, for its scroll position: a
 * tab, with the Prompts tab's list and each call opened from it kept
 * apart. The tabs share one scroll container, and each of these keeps
 * its own position in it.
 */
export function tabContentView(tab: DrawerTab, selectedPromptEventId: string | null): string {
  if (tab !== "prompts") return tab;
  return selectedPromptEventId ? `prompts-call:${selectedPromptEventId}` : "prompts-list";
}

/** The Back button of a call open in the Prompts tab, which the drawer
 *  finds by this id to give it focus when the call opens. */
const PROMPTS_CALL_BACK_TEST_ID = "prompts-call-back";
/** An event's "← Back to run", the "Open full detail →" that opens it and
 *  the prefix of the drawer's tabs, found the same way. */
const DETAIL_BACK_TEST_ID = "back-to-session";
const OPEN_DETAIL_TEST_ID = "open-full-detail";
const DRAWER_TAB_TEST_ID_PREFIX = "drawer-tab-";
/** A run's panel, and the scroll container its tabs share. */
const DRAWER_TEST_ID = "session-drawer";
const TAB_CONTENT_TEST_ID = "session-drawer-tab-content";

/** The Prompts list's row of the call ``eventId`` in the tab content
 *  ``container``, when the list shows it. */
function promptsRowIn(container: HTMLElement, eventId: string): HTMLElement | null {
  for (const row of container.querySelectorAll<HTMLElement>('[data-testid^="prompts-row-"]')) {
    if (row.dataset.testid === `prompts-row-${eventId}`) return row;
  }
  return null;
}

/** ``row``'s distance from the top of the scroll container's view. */
function offsetIn(container: HTMLElement, row: HTMLElement): number {
  return row.getBoundingClientRect().top - container.getBoundingClientRect().top;
}

// Drawer pagination. Flat pill selector (mirrors Fleet's time-range
// pills at Fleet.tsx:492-515) in place of a dropdown so the control
// reads as inline chrome rather than a form field. Default 100 matches
// the Supervisor-approved initial cap; 50 gives operators a lighter
// option on very dense sessions.
export const EVENTS_LIMIT_OPTIONS = [50, 100] as const;
export const DEFAULT_EVENTS_LIMIT: (typeof EVENTS_LIMIT_OPTIONS)[number] = 100;

/* ---- State badge colors ---- */

type StateBadge = { bg: string; color: string; border: string };

/** A state's badge: its hue as the tint and border, and a badge text
 *  token for the label, which reads over the tint in both themes where
 *  the hue itself may not (closed's is almost the dark drawer's own
 *  surface). */
function stateBadgeOf(hue: string, text: string): StateBadge {
  return {
    bg: `color-mix(in srgb, var(${hue}) 15%, transparent)`,
    color: `var(${text})`,
    border: `color-mix(in srgb, var(${hue}) 30%, transparent)`,
  };
}

// Closed-state badge serves double duty as the safe-default when an
// unrecognised state string slips in (the lookup misses and we fall
// through to this object). Declared standalone so the fallback at
// `stateBadge` doesn't return `undefined` under noUncheckedIndexedAccess.
const CLOSED_STATE_BADGE = stateBadgeOf("--status-closed", "--event-lifecycle-badge-text");

const stateBadgeStyles: Record<string, StateBadge> = {
  active: stateBadgeOf("--status-active", "--success-badge-text"),
  idle: stateBadgeOf("--status-idle", "--warning-badge-text"),
  stale: stateBadgeOf("--status-stale", "--event-degrade-badge-text"),
  closed: CLOSED_STATE_BADGE,
  lost: stateBadgeOf("--status-lost", "--danger-badge-text"),
};

/** Whether a live change reports a state or ended_at other than
 *  ``known`` (the change the drawer last refetched for, or what it
 *  shows); with nothing known, any change does. */
function differsFrom(
  change: SessionChange,
  known: { state: string; ended_at: string | null } | null,
): boolean {
  if (!known) return true;
  return change.state !== known.state || change.ended_at !== known.ended_at;
}

/** A run's duration: start to end for an ended run, start to now for
 *  one still open. An ended run's length is fixed, so a run assembled
 *  from OpenTelemetry GenAI spans, which reaches the dashboard already
 *  closed, reads as its own length rather than its age. */
function formatDuration(startedAt: string, endedAt: string | null): string {
  const end = endedAt ? new Date(endedAt).getTime() : Date.now();
  const ms = Math.max(0, end - new Date(startedAt).getTime());
  const totalSec = Math.floor(ms / 1000);
  if (totalSec < 60) return `${totalSec}s`;
  const m = Math.floor(totalSec / 60);
  const s = totalSec % 60;
  if (m < 60) return `${m}m ${s}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

/**
 * Strip a trailing 8-digit YYYYMMDD release-date suffix from a model
 * name. "claude-haiku-4-5-20251001" → "claude-haiku-4-5". Names that
 * don't end in a date (e.g. "claude-sonnet-4-6") are returned
 * unchanged. Used by the metadata-bar Model field so the value column
 * stays narrow.
 */
function truncateModel(model: string): string {
  return model.replace(/-\d{8}$/, "");
}

/**
 * Read a typed string field off a session.context dict. Returns null
 * for missing / non-string values so callers can use ?? "—" without
 * leaking "undefined" or "[object Object]" into the UI.
 */
function ctxString(
  context: Record<string, unknown> | undefined,
  key: string,
): string | null {
  const v = context?.[key];
  return typeof v === "string" && v.length > 0 ? v : null;
}

/**
 * Build the ordered list of (key, value) rows shown in the RUNTIME
 * panel from a session.context object. Combines git/kubernetes/
 * compose/frameworks fields into single readable rows; everything
 * else falls through in the documented display order, with unknown
 * keys appended alphabetically at the end.
 */
function buildRuntimeRows(
  context: Record<string, unknown>,
): Array<{ key: string; value: string }> {
  const rows: Array<{ key: string; value: string }> = [];
  const seen = new Set<string>();

  const isEmpty = (v: unknown) =>
    v === undefined || v === null || v === "";

  const add = (key: string, value: unknown) => {
    if (isEmpty(value)) return;
    rows.push({ key, value: jsonText(value) });
    seen.add(key);
  };

  const addCombined = (
    key: string,
    parts: unknown[],
    sep: string,
    consumeKeys: string[],
  ) => {
    consumeKeys.forEach((k) => seen.add(k));
    const filtered = parts.filter((p) => !isEmpty(p)).map(jsonText);
    if (filtered.length === 0) return;
    rows.push({ key, value: filtered.join(sep) });
  };

  // Documented display order — bare fields first.
  add("hostname", context.hostname);
  add("user", context.user);
  add("process_name", context.process_name);
  add("os", context.os);
  add("arch", context.arch);
  add("python_version", context.python_version);

  // git: '{commit} · {branch} · {repo}'
  addCombined(
    "git",
    [context.git_commit, context.git_branch, context.git_repo],
    " · ",
    ["git_commit", "git_branch", "git_repo"],
  );

  add("orchestration", context.orchestration);

  // kubernetes: '{namespace} / {node}'
  addCombined(
    "kubernetes",
    [context.k8s_namespace, context.k8s_node],
    " / ",
    ["k8s_namespace", "k8s_node"],
  );

  // compose: '{project} / {service}'
  addCombined(
    "compose",
    [context.compose_project, context.compose_service],
    " / ",
    ["compose_project", "compose_service"],
  );

  // frameworks: array joined by ", "
  if (Array.isArray(context.frameworks)) {
    const joined = (context.frameworks as unknown[])
      .filter((f) => !isEmpty(f))
      .map(jsonText)
      .join(", ");
    if (joined) rows.push({ key: "frameworks", value: joined });
    seen.add("frameworks");
  } else if (!isEmpty(context.frameworks)) {
    add("frameworks", context.frameworks);
  }

  // ``mcp_servers`` is an array of objects rendered by the dedicated
  // MCP SERVERS collapsible panel below — exclude it here so the
  // alphabetical-leftover loop doesn't ``String()`` it into a
  // ``[object Object]`` row. Same pattern any future array-of-objects
  // context field should follow.
  seen.add("mcp_servers");

  // Anything else, alphabetical. The ``add()`` helper guards
  // primitive coercion via ``jsonText(value)`` — that works for
  // strings, numbers, booleans, and string-array values handled
  // explicitly above, but would render an unexpected
  // array-of-objects as ``[object Object]``. The exclusion list
  // immediately above covers every such field the sensor currently
  // emits; a future array-of-objects field should be added there.
  const remaining = Object.keys(context)
    .filter((k) => !seen.has(k))
    .sort();
  for (const k of remaining) {
    add(k, context[k]);
  }

  return rows;
}

/* ---- Main component ---- */

interface SessionDrawerProps {
  sessionId: string | null;
  onClose: () => void;
  directEventDetail?: AgentEvent | null;
  onClearDirectEvent?: () => void;
  version?: number;
  /**
   * Tab to show when the drawer opens. Re-applied whenever sessionId
   * or initialTab changes, so callers (e.g. the Investigate camera
   * icon) can deep-link directly into the Prompts tab without the
   * user having to switch from Timeline manually.
   */
  initialTab?: DrawerTab;
  /**
   * Switch the drawer to a different session_id without
   * closing it. Wired by the SubAgentsTab parent / child links so
   * "open the parent" / "open the child" rebinds the drawer in
   * place. When omitted (legacy callers) the sub-agent navigation
   * falls back to closing + a parent-owned re-open path. Pages
   * that own the drawer's session-id state should pass this so the
   * inline navigation works without a flicker.
   */
  onSwitchSession?: (sessionId: string, tab?: DrawerTab) => void;
  /**
   * When set, the drawer renders a breadcrumb header — "← Back to
   * {backLabel}" — and clicking it (or the breadcrumb) invokes
   * onBack. Used when the drawer is opened as the run drawer from
   * the agent drawer's Runs tab so the operator can return to the
   * agent. Both must be supplied together; omitted for the standard
   * Fleet / Events drawer where there is nothing to go back to.
   */
  backLabel?: string;
  onBack?: () => void;
}

export function SessionDrawer(props: SessionDrawerProps) {
  return (
    <DrawerErrorBoundary resetKey={props.sessionId} onClose={props.onClose} className="z-40">
      <RunPanel {...props} />
    </DrawerErrorBoundary>
  );
}

function RunPanel({ sessionId, onClose, directEventDetail, onClearDirectEvent, version = 0, initialTab, onSwitchSession, backLabel, onBack }: SessionDrawerProps) {
  // Page-size pill state. Resets to DEFAULT_EVENTS_LIMIT on every
  // drawer open (no localStorage per Supervisor directive for v0.3.0)
  // so a user tuning down to 50 on one session doesn't silently carry
  // the cap across to the next drawer.
  const [eventsLimit, setEventsLimit] = useState<number>(DEFAULT_EVENTS_LIMIT);
  // Adjusted during render rather than in an effect, so the reset lands
  // in the same render as the new session id.
  const [limitSessionId, setLimitSessionId] = useState(sessionId);
  if (sessionId !== limitSessionId) {
    setLimitSessionId(sessionId);
    if (sessionId) setEventsLimit(DEFAULT_EVENTS_LIMIT);
  }

  // has_more flag derived from pagination fetches; seeded to true when
  // the initial capped fetch returns exactly ``eventsLimit`` rows (a
  // reasonable signal that older history may exist). Turns false when
  // the most recent fetchOlderEvents call reports has_more=false.
  const [hasMoreOlder, setHasMoreOlder] = useState<boolean>(true);
  const [loadingOlder, setLoadingOlder] = useState<boolean>(false);
  // Version counter bumped after a "Show older" merge so the
  // cache-backed useMemo below re-reads eventsCache. Separate from
  // the Fleet-injected ``version`` prop so the two sources of live
  // updates cannot clobber each other's bumps.
  const [paginationVersion, setPaginationVersion] = useState(0);

  // Re-fetch the open run when the live stream says something the
  // drawer's own fetch cannot know. Subscribes to the fleet store and
  // bumps revalidationKey, which threads into useSession as a
  // useEffect dep so the next render fetches fresh data from the API:
  // - an mcp_server_attached event of this run, so the MCP SERVERS
  //   panel populates live;
  // - a change of this run's state or ended_at (the worker marking it
  //   stale or lost, the reaper or a client closing it, a revival),
  //   so the state badge follows without a reload;
  // - a catch-up after the stream reconnected, since anything sent
  //   while it was down is gone.
  const [revalidationKey, setRevalidationKey] = useState(0);
  // The state and ended_at the drawer shows, and the last change it
  // refetched for: a change equal to the one last refetched for (or,
  // before any, to what is shown) does not refetch again.
  const shownRunRef = useRef<{ state: string; ended_at: string | null } | null>(null);
  const requestedChangeRef = useRef<SessionChange | null>(null);
  useEffect(() => {
    // A change refetched for belongs to the run it named: the drawer
    // may now show another one (it switches runs in place).
    requestedChangeRef.current = null;
    if (!sessionId) return;
    return useFleetStore.subscribe((state, prev) => {
      const event = state.lastEvent;
      if (
        event &&
        event !== prev.lastEvent &&
        event.session_id === sessionId &&
        event.event_type === "mcp_server_attached"
      ) {
        setRevalidationKey((k) => k + 1);
      }
      // Compare with the change last refetched for, when there is one,
      // else with what the drawer shows: a refetch reads the run after
      // the change it was started for, so it shows that change or a
      // newer one, and a change arriving while it is in flight (a quick
      // revival after a stale mark) must refetch again even when it
      // matches the state still on screen.
      const change = state.lastSessionChange;
      if (
        change &&
        change !== prev.lastSessionChange &&
        change.session_id === sessionId &&
        differsFrom(change, requestedChangeRef.current ?? shownRunRef.current)
      ) {
        requestedChangeRef.current = change;
        setRevalidationKey((k) => k + 1);
      }
      if (state.resyncSeq !== prev.resyncSeq) {
        setRevalidationKey((k) => k + 1);
      }
    });
  }, [sessionId]);

  // Read anew each time a run is opened: one read before may have ended
  // since, and must not show as active with a Stop Agent button.
  const { data, loading, outdated } = useSession(sessionId, eventsLimit, revalidationKey, true);
  useEffect(() => {
    shownRunRef.current = data?.session && !outdated
      ? { state: data.session.state, ended_at: data.session.ended_at ?? null }
      : null;
  }, [data?.session, outdated]);
  const customDirectives = useFleetStore((s) => s.customDirectives);
  const [activeTab, setActiveTab] = useState<DrawerTab>(initialTab ?? "timeline");

  // Re-apply the caller-supplied initial tab whenever the drawer is
  // re-opened on a different session, or the caller switches the
  // requested tab. Without this, switching from Timeline -> Prompts
  // via the Investigate camera icon would only work the first time
  // -- subsequent opens would land on whatever tab the user last
  // selected manually.
  const [tabRequest, setTabRequest] = useState({ sessionId, initialTab });
  if (sessionId !== tabRequest.sessionId || initialTab !== tabRequest.initialTab) {
    setTabRequest({ sessionId, initialTab });
    if (sessionId && initialTab) setActiveTab(initialTab);
  }
  const [expandedEventId, setExpandedEventId] = useState<string | null>(null);
  const [selectedEventId, setSelectedEventId] = useState<string | null>(null);
  // Event id passed through from a Timeline "View Prompts →" click.
  // PromptsTab uses this to scroll the matching list row into view and
  // apply the highlight treatment so the user sees immediately which
  // event they just jumped from. Distinct from selectedEventId, which
  // drills into PromptViewer detail view; focus is a list-level state.
  const [focusedPromptEventId, setFocusedPromptEventId] = useState<
    string | null
  >(null);
  // Internal detail event — set when user clicks "Open full detail" within the drawer
  const [internalDetailEvent, setInternalDetailEvent] = useState<AgentEvent | null>(null);
  // When user clicks back, dismiss the direct event detail locally
  const [directDismissed, setDirectDismissed] = useState(false);
  // What is open belongs to its run: a call or an event's detail left
  // open would show under the next run's header. Adjusted during render,
  // so no frame of the next run shows it.
  const [openedInSessionId, setOpenedInSessionId] = useState(sessionId);
  if (sessionId !== openedInSessionId) {
    setOpenedInSessionId(sessionId);
    setSelectedEventId(null);
    setFocusedPromptEventId(null);
    setInternalDetailEvent(null);
    setDirectDismissed(false);
  }
  // Back dismisses the event the parent passed, not the next one: another
  // circle of the same run opens its own.
  const directEventId = directEventDetail?.id ?? null;
  const [passedEventId, setPassedEventId] = useState(directEventId);
  if (directEventId !== passedEventId) {
    setPassedEventId(directEventId);
    setDirectDismissed(false);
  }
  // Derive active detail event from props OR internal state
  const activeDetailEvent = directDismissed
    ? internalDetailEvent
    : (directEventDetail ?? internalDetailEvent);
  const detailOpen = activeDetailEvent !== null;
  const [runtimeExpanded, setRuntimeExpanded] = useState(false);
  const [mcpServersExpanded, setMcpServersExpanded] = useState(false);

  // The tabs share one scroll container; each view of it (a tab, the
  // Prompts list, a call opened from it) keeps its own position, so a
  // tab opens at its own top the first time and where the user left it
  // after that, never at another tab's offset, and "← Back to event
  // list" returns the list to where it was when the call was opened.
  // Recorded on every scroll; a run of its own starts with none.
  const scrollPositions = useRef<Map<string, number>>(new Map());
  // The mounted panels by run (the one of a run switched away from is
  // still sliding out), and the open run's. By run, because a quick
  // return to a run brings its panel back without mounting it again. A
  // control or the scroll container is looked up in the open run's panel
  // when it is needed: a ref to one of its own would still point into the
  // other run's panel after such a return, and be cleared with it.
  const panels = useRef<Map<string, HTMLElement>>(new Map());
  const openPanel = useRef<HTMLElement | null>(null);
  const attachPanel = useCallback((el: HTMLDivElement | null) => {
    const run = el?.dataset.sessionId;
    if (!el || !run) return;
    const mounted = panels.current;
    mounted.set(run, el);
    return () => {
      if (mounted.get(run) === el) mounted.delete(run);
    };
  }, []);
  const inOpenPanel = (testId: string): HTMLElement | null =>
    openPanel.current?.querySelector<HTMLElement>(`[data-testid="${testId}"]`) ?? null;
  // The controls outside the drawer that have held focus, oldest first:
  // closing the drawer returns focus to the last one still on the page,
  // which is what opened it, or, when that closed as the drawer opened
  // (the event drawer's "View entire run →"), what had focus before it.
  const focusedOutside = useRef<Set<HTMLElement | SVGElement>>(new Set());
  useEffect(() => {
    const record = ({ target }: FocusEvent) => {
      if (!(target instanceof HTMLElement || target instanceof SVGElement)) return;
      if (target.closest(`[data-testid="${DRAWER_TEST_ID}"]`)) return;
      const held = focusedOutside.current;
      for (const el of held) if (!el.isConnected) held.delete(el);
      held.delete(target);
      held.add(target);
    };
    document.addEventListener("focusin", record);
    return () => document.removeEventListener("focusin", record);
  }, []);
  const keepFocusInDrawer = useCallback((control: HTMLElement | null): boolean => {
    const panel = openPanel.current;
    if (!panel || panel.contains(control)) return false;
    panel.focus({ preventScroll: true });
    return true;
  }, []);
  // The call open in the Prompts tab, and, when it was opened from the
  // list, its row's distance from the top of the tab content then. "←
  // Back to event list" returns to THAT row however the list changed
  // meanwhile (on a live run new calls arrive at the list's top while a
  // call is open, which moves every row down): it puts the row back at
  // that distance, or, for a call opened from the Timeline's "View
  // Prompts →", scrolls its highlighted row into view; then focuses it,
  // or the Prompts tab when the row is no longer in the list.
  const openedPromptRow = useRef<{ id: string; offsetTop: number | null } | null>(null);
  // Set while a call the user just opened waits to be shown: the control
  // that opened it goes away with the view it was in, so focus moves to
  // the call's Back button instead of falling to the page. Not set when
  // the user returns to the Prompts tab with a call still open.
  const focusOpenedCall = useRef(false);
  // Set when the user opens an event's full detail or goes back from it:
  // the control they pressed goes away with the view it was in. The
  // return names the event, whose row has the control that opened it.
  const focusOpenedDetail = useRef(false);
  const returnFromDetail = useRef<string | null>(null);
  const contentView = tabContentView(activeTab, selectedEventId);
  useLayoutEffect(() => {
    scrollPositions.current = new Map();
    openedPromptRow.current = null;
    focusOpenedCall.current = false;
    focusOpenedDetail.current = false;
    returnFromDetail.current = null;
    // The control the user pressed to switch runs or to close the drawer
    // slides out with the previous run's panel and is then removed: focus
    // goes to the next run's panel, or back to where it was outside the
    // drawer. Focus outside the drawer stays where it is.
    const previous = openPanel.current;
    openPanel.current = sessionId ? (panels.current.get(sessionId) ?? null) : null;
    if (previous !== openPanel.current && previous?.contains(document.activeElement)) {
      const next = openPanel.current ?? [...focusedOutside.current].filter((el) => el.isConnected).at(-1);
      next?.focus({ preventScroll: true });
    }
  }, [sessionId]);
  useLayoutEffect(() => {
    const el = inOpenPanel(TAB_CONTENT_TEST_ID);
    if (!el) return;
    const promptsTab = inOpenPanel(DRAWER_TAB_TEST_ID_PREFIX + "prompts");
    el.scrollTop = scrollPositions.current.get(contentView) ?? 0;
    if (focusOpenedCall.current) {
      focusOpenedCall.current = false;
      const back = el.querySelector<HTMLElement>(`[data-testid="${PROMPTS_CALL_BACK_TEST_ID}"]`);
      (back ?? promptsTab)?.focus({ preventScroll: true });
      return;
    }
    const opened = openedPromptRow.current;
    if (contentView !== tabContentView("prompts", null) || !opened) return;
    openedPromptRow.current = null;
    const row = promptsRowIn(el, opened.id);
    if (!row) {
      promptsTab?.focus();
      return;
    }
    row.focus({ preventScroll: true });
    if (opened.offsetTop === null) {
      row.scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    el.scrollTop += offsetIn(el, row) - opened.offsetTop;
    const box = row.getBoundingClientRect();
    const view = el.getBoundingClientRect();
    if (box.top < view.top || box.bottom > view.bottom) row.scrollIntoView({ block: "nearest" });
    // An event's detail replaces the tab content: back from it, the view
    // is a new container, and returns to its position too. A run's own
    // view starts at its top, also when its panel comes back mid-slide
    // with the offset it was left at.
  }, [contentView, detailOpen, sessionId]);
  useLayoutEffect(() => {
    const panel = openPanel.current;
    if (!panel) return;
    const control = (testId: string) => panel.querySelector<HTMLElement>(`[data-testid="${testId}"]`);
    if (detailOpen) {
      if (focusOpenedDetail.current) control(DETAIL_BACK_TEST_ID)?.focus({ preventScroll: true });
      focusOpenedDetail.current = false;
      return;
    }
    const returned = returnFromDetail.current;
    returnFromDetail.current = null;
    if (returned === null) return;
    // One row is expanded at a time; it is the opened event's unless the
    // event was opened from outside the drawer.
    const opener = returned === expandedEventId ? control(OPEN_DETAIL_TEST_ID) : null;
    (opener ?? control(DRAWER_TAB_TEST_ID_PREFIX + activeTab) ?? panel).focus();
  }, [detailOpen]); // eslint-disable-line react-hooks/exhaustive-deps -- acts on the change alone, with that render's row and tab

  // Filter the fleet-wide custom directive list down to ones
  // registered for this session's flavor. The Directives tab button
  // and its content are gated on this being non-empty. A session that
  // runs no custom handlers gets none, even when a sensor registered
  // directives under the same flavor: an observer session (Claude Code
  // over OpenTelemetry) has no channel a directive could reach, and the
  // Claude Code plugin and the Agent SDK answer a custom directive with
  // an error. See dashboard/src/lib/directives.ts.
  const drawerSession = data?.session;
  const sessionFlavor = drawerSession?.flavor;
  const sessionTakesDirectives =
    !!drawerSession && sessionRunsCustomDirectives(drawerSession);
  const flavorDirectives = useMemo(() => {
    if (!sessionFlavor || !sessionTakesDirectives) return [];
    return customDirectives.filter((d) => d.flavor === sessionFlavor);
  }, [customDirectives, sessionFlavor, sessionTakesDirectives]);

  // Gate the Sub-agents tab. The tab surfaces when EITHER
  // this session is a sub-agent (has parent_session_id) OR it has
  // spawned at least one child. The cheap-check here only knows
  // about the parent linkage; the children-spawned case needs a
  // server fetch (the SubAgentsSection performs it). For the tab-
  // gating step we make a simpler call: if the session is a child,
  // always show the tab; otherwise show iff the SUB-AGENTS section
  // has children. To avoid a flicker on root sessions that don't
  // yet know their child count, we eagerly fetch a children-count
  // hint. Fetch is keyed on session_id so opening + reopening a
  // session re-fires.
  // Child count is the source of truth for both gating Sub-agents tab
  // visibility AND rendering the headline "→ N" relationship pill.
  // ``r.total`` carries the unpaginated count so a single ``limit=1``
  // probe covers both jobs without a second round-trip.
  const childProbeSessionId = data?.session.session_id ?? null;
  // Cheapest possible probe: limit=1 returns at most one row plus
  // the unpaginated total. Worker keeps the partial index
  // sessions_parent_session_id_idx hot so the underlying scan is
  // ~ms. A failed probe counts as no children.
  const childProbe = useKeyedFetch(childProbeSessionId, () =>
    fetchSessions({ parent_session_id: childProbeSessionId ?? "", limit: 1 }),
  );
  const childCount =
    childProbe.dataKey === childProbeSessionId && childProbe.error === null
      ? (childProbe.data?.total ?? 0)
      : 0;
  const hasChildren = childCount > 0;

  // Parent agent display name for the headline "↳ <parentName>" pill.
  // Only fired when the current session is a child (parent_session_id
  // is set). Falls back to the parent's flavor when agent_name is null
  // (legacy sessions without identity). Failure is silent — the pill simply
  // collapses to "(unknown parent)" rather than blocking the drawer.
  const parentId = data?.session.parent_session_id ?? null;
  const parentFetch = useKeyedFetch(parentId, () => fetchSession(parentId ?? "", 1));
  const parentAgentLabel =
    parentFetch.dataKey === parentId && parentFetch.error === null && parentFetch.data
      ? (parentFetch.data.session?.agent_name ?? parentFetch.data.session?.flavor ?? null)
      : null;

  const showSubAgentsTab =
    !!data?.session.parent_session_id || hasChildren;

  // Get events: prefer eventsCache (live), fall back to REST data.
  // ``eventsCache`` is a module-level Map read inside the memo body.
  // The memo intentionally re-runs on every ``version`` /
  // ``paginationVersion`` bump (which signal that the cache contents
  // changed) rather than on the Map reference, because the Map is
  // mutated in place — including ``eventsCache`` in deps would force
  // re-run on every render via reference identity but never on
  // actual content changes, which is backwards. The disable applies
  // to the deps line because eslint flags ``version`` /
  // ``paginationVersion`` as "unnecessary" — those bumps are exactly
  // the reactive signals the memo needs to honour.
  const drawerEvents = useMemo(() => {
    if (sessionId) {
      const cached = eventsCache.get(sessionId);
      if (cached && cached.length > 0) return cached;
    }
    return data?.events ?? [];
  }, [sessionId, version, paginationVersion, data?.events]); // eslint-disable-line react-hooks/exhaustive-deps

  // Whether the run's latest end says it was cut off, for the state badge.
  const lastEndInterrupted = useMemo(() => endedInterrupted(drawerEvents), [drawerEvents]);
  const endedByInterrupt = drawerSession?.state === "closed" && lastEndInterrupted;

  // Reverse once, memoized — newest first
  const displayEvents = useMemo(
    () => [...drawerEvents].reverse(),
    [drawerEvents]
  );

  // Seed the has-more flag on the initial capped fetch: if the REST
  // response returned exactly ``eventsLimit`` rows, older events may
  // exist; if it returned fewer, the session history is fully loaded.
  // Running on data.events instead of drawerEvents avoids a false
  // negative on live-WS-populated sessions where the cache already
  // exceeds the server cap.
  // Re-seed when the fetched page changes (session, size or cap); the
  // key is built from values, not the data object's identity.
  const fetchedCount = data?.events?.length ?? 0;
  const seedKey = data ? `${data.session.session_id}|${fetchedCount}|${eventsLimit}` : null;
  const [seededKey, setSeededKey] = useState<string | null>(null);
  if (seedKey !== null && seedKey !== seededKey) {
    setSeededKey(seedKey);
    setHasMoreOlder(fetchedCount >= eventsLimit);
  }

  const handleLimitChange = useCallback(
    (next: number) => {
      if (!sessionId || next === eventsLimit) return;
      // Drop every cached layer so the next fetchSession call re-
      // issues against the new cap. Without the cache drop the
      // existing useSession entry would win and the new limit would
      // appear to do nothing.
      invalidateSessionCache(sessionId);
      setEventsLimit(next);
      setHasMoreOlder(true);
      setPaginationVersion((v) => v + 1);
    },
    [sessionId, eventsLimit],
  );

  const handleLoadOlder = useCallback(async () => {
    if (!sessionId || loadingOlder || !hasMoreOlder) return;
    // The keyset cursor is the oldest event the drawer holds, in the
    // server's order (occurred_at to the microsecond, then id). Its id
    // lets the server resume right after it instead of dropping the
    // other events that share its timestamp. Every cache writer keeps
    // the list in that order, but the oldest is still looked up rather
    // than read from index 0, which costs nothing and cannot drift.
    const oldest = oldestEvent(eventsCache.get(sessionId) ?? []);
    if (!oldest) return;
    setLoadingOlder(true);
    try {
      const resp = await fetchOlderEvents(sessionId, oldest, eventsLimit);
      if (mergeSessionEvents(sessionId, resp.events ?? [])) {
        setPaginationVersion((v) => v + 1);
      }
      // Nothing older: the cache now holds the run's whole history.
      if (!resp.has_more) fullHistoryLoaded.add(sessionId);
      setHasMoreOlder(resp.has_more);
    } catch {
      // Leave hasMoreOlder alone so the user can retry; the button
      // re-enables itself when loadingOlder drops back to false.
    } finally {
      setLoadingOlder(false);
    }
  }, [sessionId, loadingOlder, hasMoreOlder, eventsLimit]);

  const session = data?.session;

  function handleViewPrompts(eventId: string) {
    setActiveTab("prompts");
    setExpandedEventId(null);
    // Land directly on PromptViewer detail for the clicked Timeline
    // event, skipping the list stop. A user drilling from a specific
    // row wants that row's detail, not a list that includes it. We
    // still set focusedPromptEventId so that when the user clicks
    // "Back to event list" from detail, the origin row is
    // highlighted and scrolled into view -- preserves Fix C
    // (03792f5) on the round trip. The call opens at its top, and Back
    // scrolls the list to its row (the list was not on screen, so there
    // is no place in it to return to).
    scrollPositions.current.delete(tabContentView("prompts", eventId));
    openedPromptRow.current = { id: eventId, offsetTop: null };
    focusOpenedCall.current = true;
    setSelectedEventId(eventId);
    setFocusedPromptEventId(eventId);
  }

  const stateBadge = stateBadgeStyles[session?.state ?? "closed"] ?? CLOSED_STATE_BADGE;

  return (
    <AnimatePresence>
      {sessionId && (
        <motion.div
          key={sessionId}
          ref={attachPanel}
          data-testid={DRAWER_TEST_ID}
          data-session-id={sessionId}
          role="group"
          aria-label={`Run ${truncateSessionId(sessionId)}`}
          tabIndex={-1}
          className="fixed right-0 top-0 z-40 flex h-full w-[520px] flex-col focus-visible:outline-solid focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-(--accent)"
          style={{
            background: "var(--surface)",
            borderLeft: "1px solid var(--border)",
          }}
          initial={{ x: 520 }}
          animate={{ x: 0 }}
          exit={{ x: 520 }}
          transition={{ type: "spring", damping: 25, stiffness: 200 }}
        >
          {/* Breadcrumb — present only when the drawer is opened as
              the run drawer from the agent drawer's Runs tab. */}
          {backLabel && onBack && (
            <button
              type="button"
              data-testid="session-drawer-back"
              onClick={onBack}
              className="flex shrink-0 items-center px-4 py-1.5 text-left"
              style={{
                border: "none",
                borderBottom: "1px solid var(--border-subtle)",
                background: "var(--bg-elevated)",
                fontSize: 11,
                fontFamily: "var(--font-mono)",
                color: "var(--accent)",
                cursor: "pointer",
              }}
            >
              ← Back to {backLabel}
            </button>
          )}
          {/* Header — 56px */}
          <div
            className="flex h-14 shrink-0 items-center justify-between px-4"
            style={{ borderBottom: "1px solid var(--border)" }}
          >
            <div className="flex items-center gap-3">
              {session && (
                <>
                  <span className="font-mono text-[13px]" style={{ color: "var(--text)" }}>
                    {truncateSessionId(session.session_id)}
                  </span>
                  {session.capture_enabled && (
                    <TooltipProvider>
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span style={{ display: "inline-flex", lineHeight: 0 }} aria-label="Prompt capture enabled">
                            <FileText size={12} strokeWidth={2.25} style={{ color: "var(--accent)" }} />
                          </span>
                        </TooltipTrigger>
                        <TooltipContent>Prompt capture enabled</TooltipContent>
                      </Tooltip>
                    </TooltipProvider>
                  )}
                  {!outdated && (
                    <span
                      data-testid="session-drawer-state"
                      data-state={session.state}
                      className="rounded-sm font-mono text-[10px] px-1.5 py-0.5"
                      style={{
                        background: stateBadge.bg,
                        color: stateBadge.color,
                        border: `1px solid ${stateBadge.border}`,
                        borderRadius: 3,
                      }}
                    >
                      {runStateLabel(session.state, endedByInterrupt)}
                    </span>
                  )}
                </>
              )}
              {!session && <span className="text-[13px]" style={{ color: "var(--text)" }}>Run</span>}
            </div>
            <div className="flex items-center gap-2">
              {session && !outdated && (
                <StopAgentControl session={session} keepFocusInDrawer={keepFocusInDrawer} />
              )}
              <button
                onClick={onClose}
                aria-label="Close drawer"
                data-testid="session-drawer-close"
                className="flex h-7 w-7 items-center justify-center rounded-sm transition-colors hover:bg-surface-hover"
              >
                <X size={16} style={{ color: "var(--text-muted)" }} />
              </button>
            </div>
          </div>

          {/* Mode 2: Event detail view */}
          {activeDetailEvent && (
            <EventDetailView
              event={activeDetailEvent}
              session={session ?? null}
              onBack={() => {
                returnFromDetail.current = activeDetailEvent.id;
                setInternalDetailEvent(null);
                setDirectDismissed(true);
                onClearDirectEvent?.();
              }}
            />
          )}

          {/* Loading. Fires until ``data`` arrives — checking only
              ``loading`` is not enough because the hook reports
              loading=false on a successful empty-events fetch (the
              session itself loaded, the Timeline is just empty). */}
          {loading && !activeDetailEvent && !data && (
            <div className="flex flex-1 items-center justify-center text-xs text-(--muted-text)">
              Loading...
            </div>
          )}

          {/* Mode 1: Session view. Body renders whenever ``data`` is
              present — independent of how many events the session
              has. Sub-agent task children commonly close without
              ever making an LLM call (the Task tool returned a
              cached / non-LLM result), so ``displayEvents`` is
              legitimately empty. The original guard
              ``displayEvents.length > 0`` made the drawer body blank
              for those rows: header rendered, metadata + tabs +
              everything else didn't. The Timeline tab below carries
              its own empty-state copy so the drop-through is
              graceful even on zero events. */}
          {!activeDetailEvent && data && (
            <>
              <ErrorBoundary
                resetKey={sessionId}
                fallback={(error) => <ErrorNotice kind="part" className="shrink-0 border-b border-border-subtle" {...error} />}
              >
                {/* Claude Code session badge — only renders for sessions
                    produced by the Claude Code plugin. Sits above the
                    metadata bar so a platform engineer opening the drawer
                    immediately sees "this is a developer Claude Code
                    session" rather than having to infer it from the
                    flavor text. Version is pulled from
                    context.frameworks["claude-code/<ver>"]; absent
                    versions collapse to just "Claude Code". */}
                {isClaudeCodeSession(data.session) && (
                  <div
                    data-testid="claude-code-badge"
                    className="flex items-center gap-2 px-4 py-2"
                    style={{
                      borderBottom: "1px solid var(--border-subtle)",
                      background: "var(--accent-glow)",
                    }}
                  >
                    {/* The visible "Claude Code" label sits right next
                        to the icon, so we suppress the icon's own
                        tooltip/aria-label to avoid screen readers
                        announcing the tool name twice. */}
                    <ClaudeCodeLogo size={20} title="" />
                    <span
                      className="text-[13px] font-semibold"
                      style={{ color: "var(--text)" }}
                    >
                      {/* S-LBL-2 centralisation: the visible label
                          comes from the shared CLIENT_TYPE_LABEL map
                          so the drawer badge can never diverge from
                          the Fleet pill / Investigate AGENT facet
                          pill / AgentTable client column. */}
                      {CLIENT_TYPE_LABEL[ClientType.ClaudeCode]}
                    </span>
                    {/* Matches the CODING AGENT pill the Investigate
                        table (pages/Investigate.tsx) and Fleet sidebar
                        (components/fleet/FleetPanel.tsx) render next to
                        the flavor name. Same component, same gating via
                        isClaudeCodeSession, so the three surfaces stay
                        aligned. */}
                    <CodingAgentBadge />
                    {(() => {
                      const v = getClaudeCodeVersion(data.session);
                      return v ? (
                        <span
                          className="font-mono text-[11px]"
                          style={{ color: "var(--muted-text)" }}
                        >
                          v{v}
                        </span>
                      ) : null;
                    })()}
                    {/* How the session reports: "via OpenTelemetry"
                        (an exporter, observe only) or "via plugin".
                        Spelled out here, where there is room; the
                        compact rows carry the OTel pill instead. */}
                    <span
                      data-testid="session-source-label"
                      data-telemetry={
                        isOtlpSession(data.session) ? TELEMETRY_OTLP : "plugin"
                      }
                      className="text-[11px]"
                      style={{ color: "var(--muted-text)" }}
                      title={
                        isOtlpSession(data.session)
                          ? OTLP_SOURCE_DESCRIPTION
                          : "Reported by the Flightdeck Claude Code plugin"
                      }
                    >
                      {isOtlpSession(data.session)
                        ? `via ${OTLP_SOURCE_LABEL}`
                        : "via plugin"}
                      {isOtlpSession(data.session) && (
                        <span className="sr-only">
                          {`: ${OBSERVE_ONLY_NOTE}`}
                        </span>
                      )}
                    </span>
                    <DrawerRelationshipPill
                      parentSessionId={data.session.parent_session_id ?? null}
                      parentAgentLabel={parentAgentLabel}
                      childCount={childCount}
                      onOpenParent={() => {
                        const pid = data.session.parent_session_id;
                        if (!pid) return;
                        if (onSwitchSession) onSwitchSession(pid);
                      }}
                      onOpenSubAgents={() => setActiveTab("sub-agents")}
                    />
                  </div>
                )}
                {/* Non-Claude-Code sessions don't have the chunky
                    branding bar but still need the headline relationship
                    pill. Render a slim badge row under the same border-
                    bottom + accent-glow treatment so the visual rhythm
                    matches the Claude Code variant. The row collapses
                    entirely when the session is lone (no parent, no
                    children) so direct-SDK root sessions don't gain
                    empty chrome. */}
                {/* An agent framework's run reported over OpenTelemetry
                    (Pydantic AI, Strands, OpenAI Agents, Google ADK):
                    the framework and its version, how it reports, the
                    trace the run came in, and whether the session holds
                    the trace's calls that no named agent made. Same row
                    treatment as the Claude Code badge above, without
                    its exporter tooltip. */}
                {!isClaudeCodeSession(data.session) && isOtlpSession(data.session) && (
                  <OtelSessionBadge
                    session={data.session}
                    relationship={
                      <DrawerRelationshipPill
                        parentSessionId={data.session.parent_session_id ?? null}
                        parentAgentLabel={parentAgentLabel}
                        childCount={childCount}
                        onOpenParent={() => {
                          const pid = data.session.parent_session_id;
                          if (!pid) return;
                          if (onSwitchSession) onSwitchSession(pid);
                        }}
                        onOpenSubAgents={() => setActiveTab("sub-agents")}
                      />
                    }
                  />
                )}
                {!isClaudeCodeSession(data.session) &&
                  !isOtlpSession(data.session) &&
                  (data.session.parent_session_id || childCount > 0) && (
                    <div
                      data-testid="session-headline-relationship"
                      className="flex items-center gap-2 px-4 py-2"
                      style={{
                        borderBottom: "1px solid var(--border-subtle)",
                        background: "var(--accent-glow)",
                      }}
                    >
                      <DrawerRelationshipPill
                        parentSessionId={data.session.parent_session_id ?? null}
                        parentAgentLabel={parentAgentLabel}
                        childCount={childCount}
                        onOpenParent={() => {
                          const pid = data.session.parent_session_id;
                          if (!pid) return;
                          if (onSwitchSession) onSwitchSession(pid);
                        }}
                        onOpenSubAgents={() => setActiveTab("sub-agents")}
                      />
                    </div>
                  )}
                {/* Metadata bar — labelled grid. Auto-fits items into a
                    flowing two-row layout (identity on top, metrics
                    below) so the bar doesn't wrap unreadably on the
                    520px drawer. Each cell renders a small uppercase
                    label above a mono value; OS / orchestration icons
                    sit inline with the Platform field, the provider
                    logo sits inline with the Model field. */}
                <MetadataBar session={data.session} outdated={outdated} />


                {/* Runtime context panel — only renders when the session
                    has a non-empty `context` object (set once at sensor
                    init from the pluggable collector chain). Collapsed by
                    default to keep the drawer chrome compact. */}
                <RuntimePanel
                  context={data.session.context}
                  expanded={runtimeExpanded}
                  onToggle={() => setRuntimeExpanded((v) => !v)}
                />

                {/* MCP servers panel. Hidden when the session
                    connected to no MCP server (the array is missing or
                    empty). At-rest the row shows ``name · transport`` per
                    server; expanded reveals the full fingerprint
                    (version, protocol, capabilities, instructions). */}
                <MCPServersPanel
                  context={data.session.context}
                  flavor={data.session.flavor ?? null}
                  expanded={mcpServersExpanded}
                  onToggle={() => setMcpServersExpanded((v) => !v)}
                />

              </ErrorBoundary>

              {/* Tab bar -- "Directives" tab only renders when the
                  session's flavor has at least one registered
                  custom directive AND the session runs custom
                  handlers (sessionRunsCustomDirectives: a sensor
                  session; never an observer, a plugin or an Agent
                  SDK run). "Sub-agents" tab only renders when
                  the session is a sub-agent (has parent_session_id)
                  or has spawned children — the "no placeholder
                  UI" floor (Rule 17): the tab is gated on its
                  content, not always-on. Hidden entirely otherwise
                  so users aren't confronted with a dead tab. */}
              <div
                className="flex h-9 shrink-0 items-end gap-4 px-4"
                style={{ borderBottom: "1px solid var(--border)" }}
                data-testid="session-drawer-tab-bar"
              >
                {(
                  [
                    "timeline",
                    "prompts",
                    ...(showSubAgentsTab ? ["sub-agents" as const] : []),
                    ...(flavorDirectives.length > 0 ? ["directives" as const] : []),
                  ] as DrawerTab[]
                ).map((tab) => (
                  <button
                    key={tab}
                    data-testid={DRAWER_TAB_TEST_ID_PREFIX + tab}
                    className="pb-2 text-xs font-medium capitalize transition-colors"
                    style={activeTab === tab
                      ? { color: "var(--text)", borderBottom: "2px solid var(--accent)" }
                      : { color: "var(--muted-text)" }}
                    onClick={() => setActiveTab(tab)}
                  >
                    {tab === "timeline"
                      ? "Timeline"
                      : tab === "prompts"
                        ? "Prompts"
                        : tab === "sub-agents"
                          ? "Sub-agents"
                          : "Directives"}
                  </button>
                ))}
              </div>

              {/* Token usage bar */}
              <div className="shrink-0 px-3 py-1.5">
                <TokenUsageBar
                  tokensUsed={data.session.tokens_used}
                  tokenLimit={data.session.token_limit}
                  warn_at_pct={data.session.warn_at_pct}
                  degrade_at_pct={data.session.degrade_at_pct}
                  block_at_pct={data.session.block_at_pct}
                />
              </div>

              {/* Tab content */}
              <div
                className="flex-1 overflow-y-auto"
                data-testid={TAB_CONTENT_TEST_ID}
                onScroll={(e) => {
                  scrollPositions.current.set(contentView, e.currentTarget.scrollTop);
                }}
              >
                <ErrorBoundary
                  resetKey={contentView}
                  fallback={(error) => <ErrorNotice kind="part" {...error} />}
                >
                  {activeTab === "timeline" && (
                    <EventFeed
                      events={displayEvents}
                      attachments={data?.attachments ?? []}
                      fullHistory={sessionId !== null && fullHistoryLoaded.has(sessionId)}
                      expandedEventId={expandedEventId}
                      onToggleExpand={(id) => setExpandedEventId(expandedEventId === id ? null : id)}
                      onViewPrompts={handleViewPrompts}
                      onOpenDetail={(event) => {
                        focusOpenedDetail.current = true;
                        setInternalDetailEvent(event);
                      }}
                      eventsLimit={eventsLimit}
                      onLimitChange={handleLimitChange}
                      hasMoreOlder={hasMoreOlder}
                      loadingOlder={loadingOlder}
                      onLoadOlder={handleLoadOlder}
                    />
                  )}
                  {activeTab === "prompts" && (
                    <PromptsTab
                      session={data?.session ?? null}
                      events={displayEvents}
                      selectedEventId={selectedEventId}
                      focusedEventId={focusedPromptEventId}
                      onSelectEvent={(id) => {
                        if (id !== null) {
                          // A call opened from the list opens at its top;
                          // Back returns to its row, where it is now.
                          scrollPositions.current.delete(tabContentView("prompts", id));
                          const el = inOpenPanel(TAB_CONTENT_TEST_ID);
                          const row = el ? promptsRowIn(el, id) : null;
                          openedPromptRow.current = { id, offsetTop: el && row ? offsetIn(el, row) : null };
                          focusOpenedCall.current = true;
                        }
                        setSelectedEventId(id);
                        // Clear the focused-row treatment only when
                        // the user selects a different event from the
                        // list. When id === null (Back to event
                        // list), preserve focus so the origin row is
                        // still highlighted -- that's what makes the
                        // Timeline → detail → Back round trip land
                        // the user back on their originating row.
                        if (id !== null && id !== focusedPromptEventId) {
                          setFocusedPromptEventId(null);
                        }
                      }}
                    />
                  )}
                  {activeTab === "sub-agents" && (
                    <SubAgentsTab
                      session={data.session}
                      events={drawerEvents}
                      onOpenSession={(id, tab) => {
                        // When the SubAgentsTab signals a target tab
                        // (e.g. "View N more in Timeline tab" footer
                        // click), switch tabs locally before the
                        // session rebind. The local activeTab state
                        // persists across the rebind because the host
                        // page's onSwitchSession passes initialTab=
                        // undefined, and the initial-tab request only
                        // re-applies when initialTab is truthy. Net
                        // result: drawer rebinds to the new session
                        // AND lands on the requested tab without
                        // every host page needing to thread a tab
                        // hint of its own.
                        if (tab) setActiveTab(tab);
                        if (onSwitchSession) {
                          onSwitchSession(id, tab);
                        } else {
                          // Legacy fallback: close the drawer and let
                          // the URL state pick up. Pages that wire
                          // ``onSwitchSession`` skip this branch and
                          // get an in-place rebind without flicker.
                          // Synchronous URL update — onClose() returns
                          // synchronously so React has already committed
                          // the close-drawer render by the time the
                          // location assignment fires. The previous
                          // setTimeout(0) wrapper was a banned pattern
                          // (typescript guidelines: "no setTimeout(0)
                          // to wait for the next tick") and added no
                          // value vs the synchronous form.
                          onClose();
                          window.location.search = `session=${encodeURIComponent(id)}`;
                        }
                      }}
                    />
                  )}
                  {activeTab === "directives" && (
                    <div
                      className="p-3"
                      data-testid="directives-tab-content"
                    >
                      {flavorDirectives.map((d) => (
                        <DirectiveCard
                          key={d.id}
                          directive={d}
                          sessionId={data.session.session_id}
                        />
                      ))}
                    </div>
                  )}
                </ErrorBoundary>
              </div>
            </>
          )}
        </motion.div>
      )}
    </AnimatePresence>
  );
}

/* ---- Runtime context panel ---- */

interface RuntimePanelProps {
  context?: Record<string, unknown>;
  expanded: boolean;
  onToggle: () => void;
}

/**
 * Collapsible RUNTIME panel rendered between the metadata bar and the
 * tab bar. Hidden entirely when `context` is missing or empty -- the
 * sensor only sets context once at init() from the collector chain
 * (process / OS / orchestration / framework), and many deployments
 * will simply not have anything to show.
 */
function RuntimePanel({ context, expanded, onToggle }: RuntimePanelProps) {
  const rows = useMemo(
    () => (context ? buildRuntimeRows(context) : []),
    [context],
  );
  if (rows.length === 0) return null;

  return (
    <div
      data-testid="runtime-panel"
      style={{
        background: "var(--bg-elevated)",
        borderBottom: "1px solid var(--border-subtle)",
      }}
    >
      <button
        type="button"
        onClick={onToggle}
        data-testid="runtime-panel-toggle"
        className="flex w-full items-center gap-2 px-3 py-1.5 text-left transition-colors hover:bg-surface-hover"
        style={{
          fontSize: 11,
          fontWeight: 600,
          letterSpacing: "0.06em",
          textTransform: "uppercase",
          color: "var(--text-secondary)",
        }}
        aria-expanded={expanded}
      >
        <span
          style={{
            display: "inline-block",
            transform: expanded ? "rotate(90deg)" : "rotate(0deg)",
            transition: "transform 150ms ease",
            color: "var(--muted-text)",
          }}
        >
          ▶
        </span>
        <span>Runtime</span>
        <span
          style={{
            color: "var(--muted-text)",
            fontWeight: 400,
            textTransform: "none",
            letterSpacing: 0,
          }}
        >
          ({rows.length})
        </span>
      </button>
      {expanded && (
        <div
          data-testid="runtime-panel-grid"
          style={{
            display: "grid",
            gridTemplateColumns: "110px 1fr",
            gap: "3px 12px",
            padding: "8px 12px",
          }}
        >
          {rows.map((row) => (
            <Fragment key={row.key}>
              <div
                data-testid={`runtime-key-${row.key}`}
                style={{
                  fontSize: 11,
                  color: "var(--muted-text)",
                }}
              >
                {row.key}
              </div>
              <div
                data-testid={`runtime-value-${row.key}`}
                style={{
                  fontSize: 12,
                  fontFamily: "var(--font-mono)",
                  color: "var(--text)",
                  wordBreak: "break-all",
                }}
              >
                {row.value}
              </div>
            </Fragment>
          ))}
        </div>
      )}
    </div>
  );
}

/* ---- MCP servers panel ---- */

interface MCPServersPanelProps {
  context: Record<string, unknown> | undefined;
  /** Session flavor — used to resolve the per-server policy
   *  decision pill against the right scope. Null when the
   *  session lacks a flavor (rare; the resolve falls back to
   *  the global policy). */
  flavor: string | null;
  expanded: boolean;
  onToggle: () => void;
}

function serverDecisionKey(s: MCPServerEntry, idx: number): string {
  return `${s.name ?? `unknown-${idx}`}|${s.server_url ?? ""}`;
}

interface MCPServerEntry {
  name?: string;
  transport?: string | null;
  protocol_version?: string | number;
  version?: string | null;
  capabilities?: Record<string, unknown>;
  instructions?: string | null;
  /** The server's address, for the MCP Protection Policy resolve pill. Empty
   *  string when the transport didn't expose one. Not displayed: an older
   *  session holds a command with the credentials among its arguments. */
  server_url?: string;
}

/**
 * Collapsible MCP SERVERS panel rendered below RUNTIME in the session
 * drawer. Hidden entirely when ``context.mcp_servers`` is missing or
 * empty -- only sessions that connected to at least one MCP server
 * surface this panel.
 *
 * At-rest the row shows ``name · transport`` per server. Expanded
 * reveals the full fingerprint per server: protocol version, server
 * version, capabilities (one row per non-null capability key), and
 * instructions. The fingerprint shape matches
 * ``dashboard/tests/e2e/fixtures/mcp-events.json`` exactly — that
 * fixture is the contract for this rendering.
 *
 * ``protocol_version`` arrives as a string or an integer, depending on
 * protocol version negotiation in the MCP SDK. It is made text like the
 * other fields and shown as sent, so a future spec change is visible to
 * operators verbatim.
 */
function MCPServersPanel({ context, flavor, expanded, onToggle }: MCPServersPanelProps) {
  const servers = useMemo<MCPServerEntry[]>(() => {
    if (!context) return [];
    const raw = (context as { mcp_servers?: unknown }).mcp_servers;
    if (!Array.isArray(raw)) return [];
    // The context takes any JSON, so each text field is made one here.
    const text = (v: unknown) => (v == null ? undefined : jsonText(v));
    return raw
      .filter((s): s is Record<string, unknown> => typeof s === "object" && s !== null)
      .map((s) => ({
        name: text(s.name),
        transport: text(s.transport),
        protocol_version: text(s.protocol_version),
        version: text(s.version),
        capabilities: (s.capabilities ?? undefined) as MCPServerEntry["capabilities"],
        instructions: text(s.instructions),
        // The Claude Code plugin sends it as ``endpoint``.
        server_url: text(s.server_url ?? s.endpoint),
      }));
  }, [context]);

  // Per-server policy decision. Lazy-loaded on first
  // expand so a session that never opens the panel doesn't fire
  // resolve calls. Stored keyed by ``${name}|${url}`` so two
  // servers with the same display name but different URLs each
  // resolve independently.
  const [decisions, setDecisions] = useState<Record<string, MCPServerDecision>>(
    {},
  );

  useEffect(() => {
    if (!expanded) return;
    if (servers.length === 0) return;

    const targets = servers
      .map((s, idx) => ({
        idx,
        name: s.name ?? "",
        url: s.server_url ?? "",
        key: serverDecisionKey(s, idx),
      }))
      .filter((t) => decisions[t.key] === undefined);

    if (targets.length === 0) return;

    // A target with no decision yet renders as loading (the decision
    // text treats a missing entry and "loading" alike), so nothing is
    // written until a result arrives. If the effect re-runs before
    // then, the cancelled batch's targets are still undecided and are
    // requested again.
    let cancelled = false;
    Promise.all(
      targets.map(async (t) => {
        if (!t.url || !t.name) {
          return [t.key, { kind: "missing" } as MCPServerDecision] as const;
        }
        try {
          const result = await resolveMCPPolicy({
            flavor: flavor ?? undefined,
            server_url: t.url,
            server_name: t.name,
          });
          return [t.key, { kind: "ok", result } as MCPServerDecision] as const;
        } catch (err) {
          return [
            t.key,
            {
              kind: "error",
              message:
                err instanceof Error ? err.message : "resolve failed",
            } as MCPServerDecision,
          ] as const;
        }
      }),
    ).then((entries) => {
      if (cancelled) return;
      setDecisions((prev) => {
        const next = { ...prev };
        for (const [key, decision] of entries) {
          next[key] = decision;
        }
        return next;
      });
    });

    return () => {
      cancelled = true;
    };
    // ``decisions`` is read inside the effect body to compute
    // ``targets`` (skip already-decided keys) but is intentionally
    // omitted from the deps array: including it would re-fire the
    // effect when results land and cancel nothing useful. The effect
    // runs only when the underlying inputs (expanded / servers /
    // flavor) change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded, servers, flavor]);

  if (servers.length === 0) return null;

  return (
    <div
      data-testid="mcp-servers-panel"
      style={{
        background: "var(--bg-elevated)",
        borderBottom: "1px solid var(--border-subtle)",
      }}
    >
      <button
        type="button"
        onClick={onToggle}
        data-testid="mcp-servers-panel-toggle"
        className="flex w-full items-center gap-2 px-3 py-1.5 text-left transition-colors hover:bg-surface-hover"
        style={{
          fontSize: 11,
          fontWeight: 600,
          letterSpacing: "0.06em",
          textTransform: "uppercase",
          color: "var(--text-secondary)",
        }}
        aria-expanded={expanded}
      >
        <span
          style={{
            display: "inline-block",
            transform: expanded ? "rotate(90deg)" : "rotate(0deg)",
            transition: "transform 150ms ease",
            color: "var(--muted-text)",
          }}
        >
          ▶
        </span>
        <span>MCP servers</span>
        <span
          style={{
            color: "var(--muted-text)",
            fontWeight: 400,
            textTransform: "none",
            letterSpacing: 0,
          }}
        >
          ({servers.length})
        </span>
        {!expanded && (
          <span
            data-testid="mcp-servers-panel-summary"
            className="ml-2 truncate font-mono"
            style={{
              fontSize: 11,
              fontWeight: 400,
              letterSpacing: 0,
              textTransform: "none",
              color: "var(--muted-text)",
            }}
          >
            {servers
              .map((s) => formatServerSummary(s))
              .join(", ")}
          </span>
        )}
      </button>
      {expanded && (
        <div
          data-testid="mcp-servers-panel-grid"
          style={{
            padding: "8px 12px",
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          {servers.map((server, idx) => (
            <MCPServerRow
              key={`${server.name ?? "unknown"}-${idx}`}
              server={server}
              index={idx}
              decision={decisions[serverDecisionKey(server, idx)]}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function formatServerSummary(s: MCPServerEntry): string {
  const parts: string[] = [];
  if (s.name) parts.push(s.name);
  if (s.transport) parts.push(s.transport);
  return parts.length > 0 ? parts.join(" · ") : "unknown server";
}

function MCPServerRow({
  server,
  index,
  decision,
}: {
  server: MCPServerEntry;
  index: number;
  decision: MCPServerDecision | undefined;
}) {
  const id = server.name ?? `unknown-${index}`;
  const protocol =
    server.protocol_version == null ? "—" : String(server.protocol_version);
  const capabilities = Object.entries(server.capabilities ?? {}).filter(
    ([, v]) => v != null && v !== false,
  );
  return (
    <div
      data-testid={`mcp-server-row-${id}`}
      style={{
        display: "grid",
        gridTemplateColumns: "120px 1fr",
        gap: "3px 12px",
        padding: "6px 8px",
        background: "var(--bg)",
        border: "1px solid var(--border-subtle)",
        borderRadius: 4,
      }}
    >
      <DetailLabel>name</DetailLabel>
      <DetailValue>
        <span className="inline-flex items-center gap-2">
          {/* The testid scopes to the name span only so test
              assertions like toHaveText(server.name) match the
              name verbatim — wrapping the whole DetailValue
              concatenated the inline decision text (e.g. "no URL"
              from MCPServerDecisionText) into a single string
              that broke T25's exact-text assertion. */}
          <span data-testid={`mcp-server-name-${id}`}>
            {server.name ?? "unknown"}
          </span>
          <MCPServerDecisionText decision={decision} testId={id} />
        </span>
      </DetailValue>
      <DetailLabel>transport</DetailLabel>
      <DetailValue testId={`mcp-server-transport-${id}`}>
        {server.transport ?? "—"}
      </DetailValue>
      <DetailLabel>protocol</DetailLabel>
      <DetailValue testId={`mcp-server-protocol-${id}`}>{protocol}</DetailValue>
      {server.version != null && (
        <>
          <DetailLabel>version</DetailLabel>
          <DetailValue testId={`mcp-server-version-${id}`}>
            {server.version}
          </DetailValue>
        </>
      )}
      {capabilities.length > 0 && (
        <>
          <DetailLabel>capabilities</DetailLabel>
          <DetailValue testId={`mcp-server-capabilities-${id}`}>
            {capabilities.map(([k]) => k).join(", ")}
          </DetailValue>
        </>
      )}
      {server.instructions && (
        <>
          <DetailLabel>instructions</DetailLabel>
          <DetailValue testId={`mcp-server-instructions-${id}`}>
            {server.instructions}
          </DetailValue>
        </>
      )}
    </div>
  );
}

function DetailLabel({ children }: { children: React.ReactNode }) {
  return (
    <div style={{ fontSize: 11, color: "var(--muted-text)" }}>{children}</div>
  );
}

function DetailValue({
  children,
  testId,
}: {
  children: React.ReactNode;
  testId?: string;
}) {
  return (
    <div
      data-testid={testId}
      style={{
        fontSize: 12,
        fontFamily: "var(--font-mono)",
        color: "var(--text)",
        wordBreak: "break-all",
      }}
    >
      {children}
    </div>
  );
}


/* ---- Metadata bar (labelled grid) ---- */

const META_LABEL_STYLE: React.CSSProperties = {
  fontSize: 10,
  color: "var(--muted-text)",
  textTransform: "uppercase",
  letterSpacing: "0.06em",
  marginBottom: 2,
  whiteSpace: "nowrap",
  fontFamily: "var(--font-ui)",
};

/**
 * Flex container for the value slot. Keeps icons and text inline on
 * one row, min-width: 0 lets the child text span shrink below its
 * intrinsic width so the ellipsis fix below actually kicks in.
 *
 * Why this is a flex container and not a plain block with
 * `text-overflow: ellipsis`: when an icon + text live together inside
 * a block with `overflow: hidden`, the browser clips the overflowing
 * content but `text-overflow` only paints an ellipsis for DIRECT
 * overflowing text. Wrapping them in `inline-flex` turned the whole
 * icon+text group into a single atomic inline box, which the parent
 * then clipped mid-glyph without any ellipsis indicator (the
 * "claude-sonnet-" bug). The fix is to make the value slot the flex
 * container, hoist the icons to be flex siblings of the text, and
 * attach the ellipsis styles to the text span directly -- now the
 * text element itself has a non-zero computed width, is marked as
 * `overflow: hidden; text-overflow: ellipsis`, and the browser can
 * compute and paint the ellipsis.
 */
const META_VALUE_STYLE: React.CSSProperties = {
  display: "flex",
  alignItems: "center",
  gap: 4,
  fontSize: 12,
  fontFamily: "var(--font-mono)",
  color: "var(--text)",
  minWidth: 0,
};

/**
 * Style for a flex-shrinkable text span inside a MetadataCell value
 * slot. Attach this to any text node that shares a cell with an icon
 * (or that needs explicit ellipsis behaviour). min-width: 0 is the
 * key piece: it overrides the flex-item default of `min-width: auto`,
 * which would otherwise keep the span at its intrinsic content width
 * and defeat the clip.
 */
const META_CLIP_STYLE: React.CSSProperties = {
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
  minWidth: 0,
};

interface MetadataCellProps {
  label: string;
  children: React.ReactNode;
  /** Optional native title attribute for hover tooltips. */
  title?: string;
  /** Optional testid forwarded to the cell wrapper. */
  testId?: string;
}

/**
 * Headline relationship pill. Renders the same RelationshipPill the
 * Fleet swimlane + Investigate row use, so the drawer's headline
 * carries the same "↳ <parent>" / "→ <N>" affordance the user is
 * already trained on from the table surfaces.
 *
 *   * Child mode (parent_session_id set): "↳ <parent agent name>".
 *     Click rebinds the drawer to the parent session via
 *     ``onOpenParent`` (which the caller wires to onSwitchSession).
 *   * Parent mode (childCount > 0): "→ <N>". Click switches the
 *     active tab to "sub-agents" via ``onOpenSubAgents`` so the user
 *     can inspect the children inline.
 *   * Lone (no parent, no children): renders nothing.
 */
/** How many leading hex characters of a trace id the OTel header shows:
 *  enough to tell runs apart at a glance, as the drawer's truncated
 *  session ids are; the full id is in the tooltip. */
const TRACE_ID_DISPLAY_CHARS = 8;

/**
 * The run drawer's header row for a session an agent framework
 * reported over OpenTelemetry. Names the framework (from
 * ``context.frameworks[0]``, e.g. ``pydantic_ai/2.64.0``, else the
 * session's ``framework``), says it reports via OpenTelemetry and so
 * observes only, shows the run's ``otel_trace_id`` (hand-off siblings
 * share it) and marks the trace's unattributed session
 * (``context.otel_unattributed``), which holds the calls no named
 * agent made.
 */
function OtelSessionBadge({
  session,
  relationship,
}: {
  session: SessionType;
  relationship: React.ReactNode;
}) {
  const ctx = session.context ?? {};
  const frameworks = Array.isArray(ctx.frameworks) ? ctx.frameworks : [];
  const entry = typeof frameworks[0] === "string" ? frameworks[0] : session.framework;
  const name = otlpFrameworkName(entry);
  const version = frameworkVersion(entry);
  const traceId = typeof ctx.otel_trace_id === "string" ? ctx.otel_trace_id : null;
  const unattributed = ctx.otel_unattributed === true;
  return (
    <div
      data-testid="otel-session-badge"
      className="flex flex-wrap items-center gap-2 px-4 py-2"
      style={{
        borderBottom: "1px solid var(--border-subtle)",
        background: "var(--accent-glow)",
      }}
    >
      <span
        data-testid="otel-session-framework"
        className="text-[13px] font-semibold"
        style={{ color: "var(--text)" }}
      >
        {name ?? OTLP_SOURCE_LABEL}
      </span>
      {version && (
        <span className="font-mono text-[11px]" style={{ color: "var(--muted-text)" }}>
          v{version}
        </span>
      )}
      <span
        data-testid="session-source-label"
        data-telemetry={TELEMETRY_OTLP}
        className="text-[11px]"
        style={{ color: "var(--muted-text)" }}
        title={otlpFrameworkSourceDescription(entry)}
      >
        {`via ${OTLP_SOURCE_LABEL}`}
        <span className="sr-only">{`: ${OBSERVE_ONLY_NOTE}`}</span>
      </span>
      {unattributed && (
        <span
          data-testid="otel-session-unattributed"
          className="rounded-xs font-mono text-[10px] uppercase"
          style={{
            padding: "0 4px",
            lineHeight: "14px",
            color: "var(--muted-text)",
            border: "1px solid var(--border)",
            letterSpacing: "0.04em",
          }}
          title="Model calls and tools in this trace that no named agent ran"
        >
          unattributed
        </span>
      )}
      {traceId && (
        <span
          data-testid="otel-session-trace-id"
          className="font-mono text-[11px]"
          style={{ color: "var(--muted-text)" }}
          title={`OpenTelemetry trace ${traceId}`}
        >
          trace {traceId.slice(0, TRACE_ID_DISPLAY_CHARS)}
          <span className="sr-only">{traceId.slice(TRACE_ID_DISPLAY_CHARS)}</span>
        </span>
      )}
      {relationship}
    </div>
  );
}

function DrawerRelationshipPill({
  parentSessionId,
  parentAgentLabel,
  childCount,
  onOpenParent,
  onOpenSubAgents,
}: {
  parentSessionId: string | null;
  parentAgentLabel: string | null;
  childCount: number;
  onOpenParent: () => void;
  onOpenSubAgents: () => void;
}) {
  if (parentSessionId) {
    return (
      <RelationshipPill
        mode="child"
        parentName={parentAgentLabel ?? undefined}
        onClick={onOpenParent}
        testId="drawer-headline-relationship-pill"
      />
    );
  }
  if (childCount > 0) {
    return (
      <RelationshipPill
        mode="parent"
        childCount={childCount}
        onClick={onOpenSubAgents}
        testId="drawer-headline-relationship-pill"
      />
    );
  }
  return null;
}

/**
 * One cell in the metadata grid. String children are auto-wrapped in
 * a clip-styled span; node / fragment children are rendered as-is so
 * callers can inline icons alongside text (the text node inside still
 * needs `META_CLIP_STYLE` applied explicitly).
 */
function MetadataCell({ label, children, title, testId }: MetadataCellProps) {
  // String children go through ``<TruncatedText/>`` so the cell gets
  // auto-detected ellipsis + native ``title`` hover reveal without
  // callers having to thread a ``title`` prop. Non-string children
  // keep the explicit META_CLIP_STYLE path -- they're typically
  // composite (icon + text) and the caller owns the tooltip.
  const content =
    typeof children === "string" ? (
      <TruncatedText text={children} />
    ) : (
      children
    );
  return (
    <div title={title} data-testid={testId} style={{ minWidth: 0 }}>
      <div style={META_LABEL_STYLE}>{label}</div>
      <div style={META_VALUE_STYLE}>{content}</div>
    </div>
  );
}

/**
 * Labelled metadata grid rendered between the drawer header and the
 * RUNTIME panel. Uses CSS Grid auto-fit so cells reflow into 1-3
 * columns depending on available width without wrapping mid-value.
 *
 * The Platform cell shows the OSIcon + OrchestrationIcon if either
 * has a value, plus a "Linux · x86_64 · Kubernetes" string. The Model
 * cell shows the ProviderLogo plus a date-stripped model name. Cells
 * with no data render an em-dash so the column structure stays
 * legible across sessions with mixed context coverage.
 */
function MetadataBar({
  session,
  outdated = false,
}: {
  session: SessionType;
  /** ``session`` was read before this opening of the run. */
  outdated?: boolean;
}) {
  const ctx = session.context as Record<string, unknown> | undefined;
  const os = ctxString(ctx, "os");
  const archStr = ctxString(ctx, "arch");
  const orchestration = ctxString(ctx, "orchestration");
  const pythonVersion = ctxString(ctx, "python_version");

  // OS cell content: "Linux · arm64" (omits arch if absent).
  const osText = [os, archStr].filter(Boolean).join(" · ");
  const osTooltip = [
    os,
    archStr,
    pythonVersion ? `Python ${pythonVersion}` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  // Orchestration cell content: the human label e.g. "Docker Compose".
  const orchLabel = orchestration ? getOrchestrationLabel(orchestration) : null;

  const model = session.model;

  return (
    <div
      data-testid="session-metadata-bar"
      style={{
        display: "grid",
        // minmax(140, 1fr) collapses the grid to 3 columns at the
        // 520px drawer width (inner = 496px; 3*140 + 2*16 = 452 ≤ 496,
        // 4*140 + 3*16 = 608 > 496). Each column then resolves to
        // ~155px, which is the smallest size that fits a
        // 17-char model name ("claude-sonnet-4-6") plus the provider
        // logo plus the 4px gap without triggering the ellipsis
        // clip. Anything longer than that still ellipsises cleanly.
        gridTemplateColumns: "repeat(auto-fit, minmax(140px, 1fr))",
        gap: "6px 16px",
        padding: "8px 12px",
        background: "var(--bg-elevated)",
        borderBottom: "1px solid var(--border-subtle)",
      }}
    >
      <MetadataCell label="Agent">{session.flavor}</MetadataCell>

      <MetadataCell label="Host" title={session.host ?? undefined}>
        {session.host ?? "—"}
      </MetadataCell>

      {session.token_name && (
        <MetadataCell
          label="Token"
          title={session.token_name}
          testId="metadata-token-name"
        >
          <span style={META_CLIP_STYLE}>{session.token_name}</span>
        </MetadataCell>
      )}

      {os && (
        <MetadataCell
          label="OS"
          title={osTooltip || undefined}
          testId="metadata-os"
        >
          <OSIcon os={os} size={12} />
          <span style={{ ...META_CLIP_STYLE, maxWidth: 120 }}>{osText}</span>
        </MetadataCell>
      )}

      {orchestration && orchLabel && (
        <MetadataCell
          label="Orchestration"
          title={orchLabel}
          testId="metadata-orchestration"
        >
          <OrchestrationIcon orchestration={orchestration} size={12} />
          <span style={{ ...META_CLIP_STYLE, maxWidth: 120 }}>
            {orchLabel}
          </span>
        </MetadataCell>
      )}

      <MetadataCell label="Started">
        {new Date(session.started_at).toLocaleTimeString()}
      </MetadataCell>

      <MetadataCell label="Duration">
        <span data-testid="metadata-duration">
          {/* A run last read as open may have ended since, so its
              duration waits for the new read, as its state does. */}
          {outdated && !session.ended_at
            ? "—"
            : formatDuration(session.started_at, session.ended_at)}
        </span>
      </MetadataCell>

      <MetadataCell label="Tokens">
        {session.tokens_used.toLocaleString()}
      </MetadataCell>

      <MetadataCell label="Model" title={model ?? undefined}>
        {model ? (
          <>
            <ProviderLogo provider={getProvider(model)} size={12} />
            <span style={META_CLIP_STYLE}>{truncateModel(model)}</span>
          </>
        ) : (
          "—"
        )}
      </MetadataCell>
    </div>
  );
}

/* ---- Event feed (Timeline tab) ---- */

/**
 * Zero-arg signature was previously used here; the caller in
 * SessionDrawer dropped the event id entirely, so "View Prompts →"
 * always landed on the generic list. The one-arg signature threads
 * the clicked event's id through to PromptsTab as focusedEventId.
 */
interface EventFeedProps {
  events: AgentEvent[];
  attachments: string[];
  /** The run's whole history is loaded (see ``fullHistoryLoaded``). */
  fullHistory: boolean;
  expandedEventId: string | null;
  onToggleExpand: (id: string) => void;
  onViewPrompts: (eventId: string) => void;
  onOpenDetail?: (event: AgentEvent) => void;
  // Pagination controls. The pill selector renders above the
  // event map regardless of whether any events are loaded yet, so the
  // user can tune the cap from an empty state; the "Show older"
  // button renders below the list and only when more history may
  // exist.
  eventsLimit: number;
  onLimitChange: (next: number) => void;
  hasMoreOlder: boolean;
  loadingOlder: boolean;
  onLoadOlder: () => void;
}

function EventFeed({
  events,
  attachments,
  fullHistory,
  expandedEventId,
  onToggleExpand,
  onViewPrompts,
  onOpenDetail,
  eventsLimit,
  onLimitChange,
  hasMoreOlder,
  loadingOlder,
  onLoadOlder,
}: EventFeedProps) {
  const attachIds = useMemo(
    () => attachmentStartIds(events, attachments, fullHistory),
    [events, attachments, fullHistory],
  );
  return (
    <div className="flex flex-col" data-testid="session-event-feed">
      <EventsLimitPills value={eventsLimit} onChange={onLimitChange} />
      {events.length === 0 ? (
        <div className="py-8 text-center text-xs text-(--muted-text)">
          No events recorded for this session.
        </div>
      ) : (
        // Per-row rendering lives in ./EventRow so the SubAgentsTab
        // inline mini-timeline can share the exact same component
        // (Timeline-fidelity event
        // rendering inside the Sub-agents tab — colour-pill badges,
        // streaming pills, MCP error indicators, provider logos,
        // expand-into-ExpandedEvent on click — all match this tab
        // byte-for-byte). Don't inline-duplicate this row again;
        // shape changes belong in EventRow.tsx.
        events.map((event) => {
          const isExpanded = expandedEventId === event.id;
          return (
            // Whether the row is open is part of what it shows: one that
            // failed open is drawn again once another row opens.
            <ErrorBoundary
              key={event.id}
              resetKey={`${event.id}|${isExpanded}`}
              fallback={(error) => (
                <div className="border-b border-border-subtle px-3 py-2">
                  <ErrorNotice kind="row" {...error} />
                </div>
              )}
            >
              <EventRow
                event={event}
                isAttachment={attachIds.has(event.id)}
                isExpanded={isExpanded}
                onToggleExpand={onToggleExpand}
                onViewPrompts={onViewPrompts}
                onOpenDetail={onOpenDetail}
              />
            </ErrorBoundary>
          );
        })
      )}
      {events.length > 0 && hasMoreOlder && (
        <button
          type="button"
          data-testid="show-older-events"
          disabled={loadingOlder}
          onClick={onLoadOlder}
          className="flex h-9 items-center justify-center text-xs transition-colors hover:bg-surface-hover disabled:cursor-not-allowed disabled:opacity-60"
          style={{
            color: "var(--accent)",
            borderTop: "1px solid var(--border-subtle)",
          }}
        >
          {loadingOlder ? "Loading…" : "Show older events"}
        </button>
      )}
    </div>
  );
}

// ``EventErrorIndicator`` and ``StreamingPill`` moved to ./EventRow
// alongside the per-event row component (the Sub-agents tab
// inline mini-timeline shares rendering with the Timeline tab).

/* ---- Events-limit pill selector ---- */

/**
 * Flat two-button pill selector shown at the top of the Timeline tab
 * event feed. Mirrors the Fleet time-range pill styling
 * (Fleet.tsx:492-515) so the drawer picks up the same visual
 * vocabulary rather than inventing a new control.
 */
function EventsLimitPills({
  value,
  onChange,
}: {
  value: number;
  onChange: (next: number) => void;
}) {
  return (
    <div
      data-testid="events-limit-pills"
      className="flex h-9 shrink-0 items-center gap-2 px-3"
      style={{
        borderBottom: "1px solid var(--border-subtle)",
        background: "var(--bg-elevated)",
      }}
    >
      <span
        className="uppercase"
        style={{
          fontSize: 10,
          fontWeight: 600,
          letterSpacing: "0.06em",
          color: "var(--muted-text)",
        }}
      >
        Events
      </span>
      <div className="flex gap-0.5">
        {EVENTS_LIMIT_OPTIONS.map((opt) => (
          <button
            key={opt}
            type="button"
            data-testid={`events-limit-pill-${opt}`}
            onClick={() => onChange(opt)}
            className="rounded-sm px-2.5 py-[3px] text-xs transition-colors"
            style={
              value === opt
                ? {
                    background: "var(--bg)",
                    color: "var(--text)",
                    border: "1px solid var(--border-strong)",
                  }
                : {
                    background: "transparent",
                    color: "var(--muted-text)",
                    border: "1px solid transparent",
                  }
            }
            aria-pressed={value === opt}
          >
            {opt}
          </button>
        ))}
      </div>
    </div>
  );
}

// ``ExpandedEvent`` moved to ./EventRow alongside the per-event
// row component it pairs with (the Sub-agents tab inline
// mini-timeline shares the exact same expanded-row rendering).

/* ---- Event detail view (Mode 2) ---- */

type DetailTab = "details" | "prompts" | "neighbors";

function EventDetailView({ event: initialEvent, session, onBack }: { event: AgentEvent; session: SessionType | null; onBack: () => void }) {
  const [activeTab, setActiveTab] = useState<DetailTab>("details");
  // Local swap so the originating-jump and surrounding-events click
  // can navigate within the detail view without bouncing back to the
  // session timeline.
  const [swapped, setSwapped] = useState<AgentEvent | null>(null);
  const [swapBaseId, setSwapBaseId] = useState(initialEvent.id);
  if (initialEvent.id !== swapBaseId) {
    setSwapBaseId(initialEvent.id);
    setSwapped(null);
  }
  const event = swapped ?? initialEvent;
  const badge = getBadge(event.event_type);
  const payload = {
    id: event.id, event_type: event.event_type, model: event.model,
    tokens_input: event.tokens_input, tokens_output: event.tokens_output,
    tokens_total: event.tokens_total, latency_ms: event.latency_ms,
    tool_name: event.tool_name, has_content: event.has_content, occurred_at: event.occurred_at,
  };

  const handleJumpToOriginator = async (originatingEventId: string) => {
    try {
      const resp = await fetchBulkEvents({
        from: "1970-01-01T00:00:00Z",
        session_id: event.session_id,
        limit: 200,
      });
      const found = resp.events.find((e) => e.id === originatingEventId);
      if (found) setSwapped(found);
    } catch {
      /* fail-open */
    }
  };

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex h-8 shrink-0 items-center px-3" style={{ background: "var(--bg-elevated)", borderBottom: "1px solid var(--border-subtle)" }}>
        <button className="text-xs" style={{ color: "var(--accent)" }} onClick={onBack} data-testid={DETAIL_BACK_TEST_ID}>← Back to run</button>
      </div>
      <div className="flex h-14 shrink-0 items-center gap-2 px-4" style={{ borderBottom: "1px solid var(--border)" }}>
        <span className="flex h-[18px] min-w-[88px] shrink-0 items-center justify-center whitespace-nowrap rounded-sm px-2 font-mono text-[10px] font-semibold uppercase"
          style={{ background: `color-mix(in srgb, ${badge.cssVar} 15%, transparent)`, color: badge.textVar, border: `1px solid color-mix(in srgb, ${badge.cssVar} 30%, transparent)`, borderRadius: 3 }}>
          {badge.label}
        </span>
        <span className="font-mono text-xs" style={{ color: "var(--text-secondary)" }}>{session?.flavor ?? event.flavor}</span>
        <span style={{ color: "var(--muted-text)" }}>·</span>
        <span className="font-mono text-xs" style={{ color: "var(--muted-text)" }}>{truncateSessionId(session?.session_id ?? event.session_id)}</span>
      </div>
      <div className="flex h-9 shrink-0 items-end gap-4 px-4" style={{ borderBottom: "1px solid var(--border)" }}>
        {(["details", "prompts", "neighbors"] as const).map((tab) => (
          <button key={tab} className="pb-2 text-xs font-medium capitalize transition-colors"
            style={activeTab === tab ? { color: "var(--text)", borderBottom: "2px solid var(--accent)" } : { color: "var(--muted-text)" }}
            onClick={() => setActiveTab(tab)}
            data-testid={`detail-tab-${tab}`}>
            {tab}
          </button>
        ))}
      </div>
      <div className="flex-1 overflow-y-auto">
        <ErrorBoundary
          resetKey={`${event.id}|${activeTab}`}
          fallback={(error) => <ErrorNotice kind="part" {...error} />}
        >
          {activeTab === "details" && (
            <div className="p-3 space-y-3" style={{ background: "var(--bg)" }}>
              <div className="grid gap-x-3 gap-y-1" style={{ gridTemplateColumns: "140px 1fr" }}>
                <EventSummaryRows event={event} />
              </div>
              <EnrichmentSummary event={event} onJumpToOriginator={handleJumpToOriginator} />
              <div style={{ borderTop: "1px solid var(--border-subtle)" }} />
              <SyntaxJson data={payload} />
            </div>
          )}
          {activeTab === "prompts" && (
            event.event_type === "session_signal"
              ? <SignalPromptsPanel event={event} session={session} />
              : event.has_content
                ? (
                  <PromptViewer
                    eventId={event.id}
                    clientType={event.client_type ?? session?.client_type}
                    eventType={event.event_type}
                    outputDimensions={event.payload?.output_dimensions}
                  />
                )
                : <NoEventContent event={event} session={session} />
          )}
          {activeTab === "neighbors" && (
            <div className="p-3" style={{ background: "var(--bg)" }}>
              <SurroundingEventsList event={event} onSelect={setSwapped} />
            </div>
          )}
        </ErrorBoundary>
      </div>
    </div>
  );
}

/* ---- Prompts tab ---- */

/** The event types whose stored content the run's Prompts tab lists. */
const PROMPTS_TAB_EVENT_TYPES: ReadonlySet<string> = new Set([
  "post_call",
  "tool_call",
  "mcp_tool_call",
  "mcp_prompt_get",
  EMBEDDINGS_EVENT_TYPE,
]);

export interface PromptsTabProps {
  /** The run, whose capture posture picks the empty state. */
  session: SessionType | null;
  events: AgentEvent[];
  selectedEventId: string | null;
  /**
   * Event id the user came from via a Timeline "View Prompts →"
   * click. When set (and no selectedEventId drilling into detail),
   * the matching list row renders with the accent-glow highlight so
   * the user sees the origin event; the drawer scrolls it into view on
   * "← Back to event list". Distinct from selectedEventId, which
   * replaces the list with PromptViewer.
   */
  focusedEventId: string | null;
  onSelectEvent: (id: string | null) => void;
}

export function PromptsTab({
  session,
  events,
  selectedEventId,
  focusedEventId,
  onSelectEvent,
}: PromptsTabProps) {
  // post_call carries prompt+response for an LLM turn; tool_call
  // carries content when its arguments were captured: the sensor's
  // in tool_input, the Claude Code plugin's hook as tools[] (the
  // sanitised tool input) and response[] (the tool_result, when
  // capturePrompts is also on). An MCP tool call or prompt fetch keeps
  // its arguments and result in tool_input / tool_output, and an
  // embeddings call the input its request sent. All of them belong in
  // the Prompts tab.
  const contentEvents = events.filter(
    (e) => e.has_content && PROMPTS_TAB_EVENT_TYPES.has(e.event_type),
  );
  // Where the list stands, which row has focus and which row is brought
  // into view are the drawer's (it owns the scroll container): it does so
  // only when the user arrives at the list for a reason, "← Back to event
  // list" from a call, never on a plain return to the tab.
  if (contentEvents.length === 0) {
    return <NoRunContent session={session} />;
  }

  // The viewer needs the selected event's type (an embeddings call has
  // its own view) and an embeddings call's output_dimensions.
  const selectedEvent = selectedEventId ? events.find((e) => e.id === selectedEventId) : undefined;

  if (selectedEventId) {
    return (
      <div className="flex flex-col">
        <div className="px-3 py-2" style={{ borderBottom: "1px solid var(--border)" }}>
          <Button
            variant="ghost"
            size="sm"
            className="text-xs"
            data-testid={PROMPTS_CALL_BACK_TEST_ID}
            onClick={() => onSelectEvent(null)}
          >
            ← Back to event list
          </Button>
        </div>
        {/* Under the Back button, so the list stays in reach. */}
        <ErrorBoundary
          resetKey={selectedEventId}
          fallback={(error) => <ErrorNotice kind="part" {...error} />}
        >
          <PromptViewer
            eventId={selectedEventId}
            clientType={session?.client_type}
            eventType={selectedEvent?.event_type}
            outputDimensions={selectedEvent?.payload?.output_dimensions}
          />
        </ErrorBoundary>
      </div>
    );
  }

  return (
    <div className="flex flex-col">
      {contentEvents.map((event) => {
        const badge = getBadge(event.event_type);
        const isFocused = event.id === focusedEventId;
        return (
          <button
            key={event.id}
            data-testid={`prompts-row-${event.id}`}
            data-focused={isFocused ? "true" : undefined}
            className="flex items-center gap-2 px-3 py-2 text-left text-xs transition-colors hover:bg-surface-hover"
            style={{
              borderBottom: "1px solid var(--border-subtle)",
              // Same accent-glow + accent-left treatment the fleet
              // sidebar uses for its active flavor row, so the
              // highlight reads as "selected / focused" and reuses
              // existing visual language.
              background: isFocused ? "var(--accent-glow)" : undefined,
              borderLeft: isFocused
                ? "2px solid var(--accent)"
                : "2px solid transparent",
            }}
            onClick={() => onSelectEvent(event.id)}
          >
            <span className="flex h-[18px] min-w-[88px] shrink-0 items-center justify-center whitespace-nowrap rounded-sm px-2 font-mono text-[10px] font-semibold uppercase"
              style={{ background: `color-mix(in srgb, ${badge.cssVar} 15%, transparent)`, color: badge.textVar, border: `1px solid color-mix(in srgb, ${badge.cssVar} 30%, transparent)`, borderRadius: 3 }}>
              {badge.label}
            </span>
            <span className="font-mono" style={{ color: "var(--muted-text)" }}>{new Date(event.occurred_at).toLocaleTimeString()}</span>
            <span style={{ color: "var(--text)" }}>{event.model || event.tool_name}</span>
          </button>
        );
      })}
    </div>
  );
}

