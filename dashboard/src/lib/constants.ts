/**
 * Fleet dashboard runtime constants.
 * All magic numbers live here.
 * Never hardcode these values in components or hooks.
 */

/** Maximum events retained in the live feed display buffer.
 *  Oldest events are dropped when exceeded. */
export const FEED_MAX_EVENTS = 500;

/** Maximum events buffered in the pause queue.
 *  When reached, oldest events are dropped (FIFO).
 *  Events are still in the database -- only the in-memory buffer is capped. */
export const PAUSE_QUEUE_MAX_EVENTS = 1000;

/** How long a page has to itself after a batch of live updates, or longer
 *  when the batch took longer (``lib/live-batch.ts``). A pause and an agent
 *  summary's answer apply what waits sooner. Each batch costs the page one
 *  render, which on Fleet draws the swimlane and up to ``FEED_MAX_EVENTS``
 *  feed rows, some tens of milliseconds: after a quarter of a second the
 *  page has had most of its time for the rest, and an update that waited is
 *  still shown soon enough to read as live. */
export const LIVE_BATCH_MS = 250;

/** Events per request of Fleet's history load (``useHistoricalEvents``).
 *  Half the API's 2,000-row cap per request: big enough that a typical
 *  window loads in one or two requests, small enough that the first
 *  page, which carries the window's newest events, renders quickly. */
export const HISTORY_PAGE_SIZE = 1000;

/** The most events Fleet's history load keeps for one window. The load
 *  runs newest first, so a busier window loses its oldest events, never
 *  its newest. Five pages: about what the swimlane and the feed can
 *  re-merge per page without a visible stall, and an hour of a busy
 *  fleet. */
export const HISTORY_DRAIN_MAX_EVENTS = 5000;

/** Events per request when the event deep link (``?event=``) reads a
 *  run newest first looking for its event: the API's 2,000-row cap per
 *  request, so a long run takes as few round trips as it can. */
export const EVENT_LOOKUP_PAGE_SIZE = 2000;

/** The most pages the event deep link reads before it reports the
 *  event not found: 50,000 events, far past any run the dashboard
 *  draws, so a stale link to a deleted event gives up in bounded time. */
export const EVENT_LOOKUP_MAX_PAGES = 25;

/** Number of recent events loaded from the fleet store
 *  into the live feed on initial mount. */
export const FEED_INITIAL_LOAD = 100;

// FEED_BATCH_MS removed — React 18 automatic batching makes manual timers redundant.
// SESSION_POLL_INTERVAL_MS and SESSION_INITIAL_POLL_MS removed.
// Active sessions now update exclusively via WebSocket cache injection.
// Polling was removed in favor of a single HTTP fetch on mount.

/** Minimum live feed height in pixels (resize handle lower bound). */
export const FEED_MIN_HEIGHT = 120;

/** Maximum live feed height in pixels (resize handle upper bound). */
export const FEED_MAX_HEIGHT = 600;

/** Default live feed height in pixels. */
export const FEED_DEFAULT_HEIGHT = 240;

/** LocalStorage key for persisting feed height across sessions. */
export const FEED_HEIGHT_STORAGE_KEY = "flightdeck-feed-height";

/** LocalStorage key for persisting theme preference. */
export const THEME_STORAGE_KEY = "flightdeck-theme";

/**
 * Navbar lockup image URLs, keyed by active theme. The runtime
 * Nav consumes the active-theme entry; the unit test consumes
 * both to verify the per-theme src selection. Lives here rather
 * than in App.tsx so the test can import the canonical value
 * without pulling the full App component / router / store
 * import tree into the unit test's module graph.
 */
export const LOCKUP_SRC = {
  dark: "/assets/flightdeck-lockup-dark.svg",
  light: "/assets/flightdeck-lockup-light.svg",
} as const satisfies Record<"dark" | "light", string>;

/**
 * LocalStorage key for the E2E keep-alive WS disable flag. When
 * set to "1" or "true", the dashboard's useFleet hook skips its
 * WebSocket subscription so periodic fixture-refresh events from
 * the Playwright keep-alive watchdog cannot perturb
 * IntersectionObserver virtualisation or sidebar pagination.
 * Production never sets this; the value is only written by
 * Playwright's per-project storageState bootstrap. Lives here so
 * playwright.config.ts (Node) and runtime-config.ts (browser)
 * share one source of truth — a divergent string would silently
 * break every test without a TypeScript error.
 */
export const DISABLE_KEEPALIVE_WS_STORAGE_KEY = "flightdeck-disable-keepalive-ws";


/**
 * Width constants for the resizable left panel (flavor labels +
 * session rows) in the Timeline component. The panel state lives
 * in Timeline.tsx's useState with localStorage persistence keyed
 * by LEFT_PANEL_WIDTH_KEY. Min/max are enforced on both initial
 * load and drag.
 *
 * DEFAULT_WIDTH (460): typical agent name + full pill chrome
 * fits unmodified on first load. A fully-qualified
 * ``user@host/role`` plus the trailing client-type pill,
 * agent_type badge, provider/OS/orchestration icons,
 * relationship pill, and status badge all render without
 * triggering the ellipsis fallback in the common case.
 *
 * MAX_WIDTH (640): long names + full chrome are draggable.
 * The cap is generous so an operator with a verbose sub-agent
 * role string (``alice@Build-01/general-purpose-with-context``)
 * can drag wide enough to read the whole label strip without
 * truncation.
 *
 * MIN_WIDTH (200) is the narrowest layout that keeps the
 * status badge legible.
 *
 * Below the width at which a given name fits, the agent-name
 * link ellipsis-truncates with an always-on ``title`` tooltip
 * — see SwimLane.tsx's ``swimlane-agent-name-link`` for the
 * graceful narrow-width fallback.
 */
export const LEFT_PANEL_MIN_WIDTH = 200;
export const LEFT_PANEL_MAX_WIDTH = 640;
export const LEFT_PANEL_DEFAULT_WIDTH = 460;
export const LEFT_PANEL_WIDTH_KEY = "flightdeck-left-panel-width";

/**
 * LocalStorage key for the collapsed/expanded state of the
 * fleet-wide ALL aggregate row above the AGENTS section in the
 * Fleet swimlane. Stored as ``"1"`` (collapsed) or ``"0"``
 * (expanded). Default is collapsed: once the ``/agents`` page
 * exists as the dedicated fleet-overview surface, the ALL row's
 * pulse line is redundant for most operators. The toggle bar
 * stays visible so the row can be expanded on demand; the
 * preference survives reloads via this key. See
 * ``lib/allRowCollapsed.ts``.
 */
export const ALL_ROW_COLLAPSED_KEY = "flightdeck-all-row-collapsed";

/**
 * ALL aggregate row heights in pixels.
 *
 * COLLAPSED (24): matches the AGENTS section header height
 * directly below the row, so the two stack as a single visually-
 * consistent strip when the operator has the pulse pane hidden.
 * EXPANDED (36): the historical pulse-row height — sized so the
 * aggregated 22-px event circles plus the row's vertical padding
 * fit without clipping. Keep these together with
 * ``ALL_ROW_COLLAPSED_KEY`` so the storage flag, the toggle bar
 * geometry, and the pulse-pane geometry are all sourced from one
 * place.
 */
export const ALL_ROW_HEIGHT_COLLAPSED = 24;
export const ALL_ROW_HEIGHT_EXPANDED = 36;

/**
 * Diameter in pixels of every event circle in the swimlane: the agent
 * rows and the ALL row (AggregatedSessionEvents). 22px stays above
 * EventNode's icon-size threshold (<=20 → 11px, else 13px), so the
 * circle carries the larger icon.
 */
export const EVENT_CIRCLE_SIZE = 22;

/** LocalStorage key for live feed column widths. */
export const FEED_COL_WIDTHS_KEY = "flightdeck-feed-col-widths";

/**
 * Fleet left sidebar resize constants. The sidebar is draggable on
 * its right edge, clamped to [MIN, MAX] on both init and drag, and
 * defaults to DEFAULT_WIDTH when localStorage is empty or corrupt.
 *
 * PILL_HIDE_MIN_WIDTH is a defensive floor for the CODING AGENT /
 * DEV pills in each FlavorItem. The primary narrow-width strategy
 * is flex-shrink + text-overflow:ellipsis on the pill itself so the
 * agent name stays fully rendered and the pill truncates character-
 * by-character as the sidebar narrows. The hard floor kicks in only
 * at widths so narrow even "C..." would be noise. 150 is below the
 * sidebar MIN (180) so in normal operation the gate is always true
 * and pills render with ellipsis; the constant documents intent and
 * guards against future sidebar MIN lowering.
 */
export const FLEET_SIDEBAR_MIN_WIDTH = 180;
export const FLEET_SIDEBAR_MAX_WIDTH = 600;
export const FLEET_SIDEBAR_DEFAULT_WIDTH = 240;
export const FLEET_SIDEBAR_WIDTH_KEY = "flightdeck.fleet.sidebarWidth";
export const FLEET_PILL_HIDE_MIN_WIDTH = 150;

/**
 * Investigate left-sidebar resize bounds and persistence key.
 * Mirrors the Fleet sidebar pattern (lazy-init from localStorage,
 * clamp to [MIN, MAX], persist on drag-release). The MAX is a
 * fraction of the viewport rather than an absolute pixel cap so
 * the sidebar can never eat the session table even on a 4K
 * monitor — see clampInvestigateSidebarWidth in
 * lib/investigate-sidebar-width.ts. ``MIN_WIDTH`` of 180 is the
 * narrowest layout that still fits the "STATE" facet header
 * comfortably with at least one pill on a line; ``DEFAULT_WIDTH``
 * of 260 leaves room for a typical agent_name pill on one line
 * without truncation.
 */
export const INVESTIGATE_SIDEBAR_MIN_WIDTH = 180;
export const INVESTIGATE_SIDEBAR_MAX_VIEWPORT_FRACTION = 0.4;
export const INVESTIGATE_SIDEBAR_DEFAULT_WIDTH = 260;
export const INVESTIGATE_SIDEBAR_WIDTH_KEY =
  "flightdeck.investigate.sidebarWidth";

/**
 * LocalStorage key for the "Show MCP discovery events" toggle in the
 * Fleet event filter bar. Default off — the three MCP
 * discovery event types (``mcp_tool_list`` / ``mcp_resource_list`` /
 * ``mcp_prompt_list``) are hidden from Fleet's LiveFeed and dimmed
 * in the swimlane when this preference is unset or false. Per the
 * established naming convention (``flightdeck.<surface>.<pref>``).
 */
export const FEED_SHOW_DISCOVERY_EVENTS_KEY =
  "flightdeck.feed.showDiscoveryEvents";

/** Default live feed column widths in pixels. */
export const FEED_COL_DEFAULTS = {
  flavor: 120,
  session: 80,
  type: 96,
  detail: 400,
  time: 80,
} as const;

/**
 * Fixed width of the timeline event-circles area.
 *
 * Every range (1m / 5m / 15m / 30m / 1h) renders to the same 900px
 * canvas. The xScale maps [now - rangeMs, now] to [0, 900], so wider
 * ranges produce denser circles. This is the correct trade-off:
 * fixed pixel space, no horizontal scrollbar, label intervals adapt
 * to the range. The previous proportional-width approach grew the
 * canvas to 54,000px at 1h and 324,000px at 6h, which forced
 * horizontal scroll, broke sticky-left layouts, and made historical
 * views unusable.
 */
export const TIMELINE_WIDTH_PX = 900;

/**
 * Ordered swimlane time-range options. Single source of truth for
 * the Fleet header time-range picker and the per-agent swimlane
 * modal picker, so the two surfaces can never drift apart.
 */
export const TIME_RANGE_OPTIONS = ["1m", "5m", "15m", "30m", "1h"] as const;

/**
 * Discriminated string-literal type for the swimlane time-range
 * picker. Derived from ``TIME_RANGE_OPTIONS`` so the picker UI and
 * the type system share one source of truth — adding a value to
 * the array immediately widens this type and forces every
 * ``TIMELINE_RANGE_MS`` consumer + every picker call site to
 * acknowledge the new option.
 */
export type TimeRange = (typeof TIME_RANGE_OPTIONS)[number];

/**
 * Map from time range to absolute milliseconds. The Timeline
 * component uses this for the d3 time scale domain + axis labels;
 * the per-agent modal uses it for the LiveFeed cutoff. Typed as
 * ``Record<TimeRange, number>`` so adding a ``TIME_RANGE_OPTIONS``
 * entry without a millisecond value is a compile error and so
 * consumers don't need a ``?? fallback`` for an unreachable
 * ``undefined``.
 */
export const TIMELINE_RANGE_MS: Record<TimeRange, number> = {
  "1m": 60_000,
  "5m": 300_000,
  "15m": 900_000,
  "30m": 1_800_000,
  "1h": 3_600_000,
};

/**
 * Default swimlane time range on first mount. ``1m`` is the
 * live-monitor window — what the fleet is doing right now, not the
 * last hour of history. Shared by the Fleet view and the per-agent
 * swimlane modal so both open on the same window.
 */
export const DEFAULT_TIME_RANGE: TimeRange = "1m";

/**
 * Default lookback window for the Investigate page on first
 * mount. A named constant instead of ``7 * 24 * 3600 * 1000``
 * inlined in Investigate.tsx.
 */
export const INVESTIGATE_DEFAULT_LOOKBACK_MS = 7 * 24 * 60 * 60 * 1000;

/**
 * Display duration for ephemeral success / completion toasts and
 * inline acknowledgements (DirectiveCard "Saved", FleetPanel
 * "Stopping...", SessionDrawer "Acknowledged", Settings "Token
 * created"). Extracted from four scattered inline
 * ``setTimeout(..., 2000)`` calls so a UX tuning that wants 1500
 * or 3000 ms changes ONE place.
 */
export const SUCCESS_MESSAGE_DISPLAY_MS = 2000;

/**
 * Width in pixels of the linear-gradient fade overlays at the left
 * and right edges of the Fleet swimlane scroll container (S-SWIM).
 * 32px is wide enough that the gradient reads as a soft transition
 * (not a hard edge) on a high-DPI display, and narrow enough that
 * it covers ≤4% of the timeline canvas (900 px) at default sizing
 * so it never visually amputates an event circle near the boundary.
 * Smaller values (16-20 px) feel like a stripe; larger (>48 px)
 * start eating real content.
 */
export const SWIM_FADE_WIDTH_PX = 32;

/**
 * Fraction of the swimlane scroll container's clientWidth that an
 * ArrowLeft / ArrowRight keypress scrolls. 0.5 (half-page) matches
 * the convention browser scrollbars use for PageUp/PageDown and
 * gives the user a predictable, large-enough step that two presses
 * traverse most narrow-viewport overflow without being so big that
 * a single press blows past the destination. scrollBy is called
 * with behavior:"smooth" so the visual lands cleanly.
 */
export const SWIM_KEYBOARD_SCROLL_FRACTION = 0.5;

/**
 * Grace period the operator stop-agent action gives the sensor's
 * shutdown directive to flush in-flight events before the agent
 * process exits. Mirrored at every UI call site that POSTs the stop
 * request (fleet-wide stop button in FleetPanel, per-session stop
 * button in SessionDrawer) so a single tweak adjusts the dashboard's
 * stated grace window in lockstep. Server-side enforcement happens
 * via the directive's `grace_period_ms` field.
 */
export const SHUTDOWN_GRACE_PERIOD_MS = 5000;

/**
 * How many token ids an embeddings input given as token ids shows
 * before "Show full input" (or, for each input of a list, before the
 * list's "Show full inputs") in the embeddings content viewer. A token
 * id of the OpenAI encodings is at most six digits (the largest
 * vocabulary, o200k, has about 200,000 entries), so with its ", "
 * separator one id takes up to eight characters: 35 ids stay within the
 * 280 characters a text input's preview shows.
 */
export const EMBEDDING_TOKEN_IDS_PREVIEW_COUNT = 35;
