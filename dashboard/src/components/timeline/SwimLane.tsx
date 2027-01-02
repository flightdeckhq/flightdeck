import { memo, useCallback, useMemo, useState } from "react";
import { Link } from "react-router";
import type { ScaleTime } from "d3-scale";
import { ChevronRight, Maximize2 } from "lucide-react";
import type { Session, AgentEvent } from "@/lib/types";
import { deriveRelationship } from "@/lib/relationship";
import { findLostSubAgent } from "@/lib/swimlane-lost-sub-agent";
import {
	ClientType,
	type ClientType as ClientTypeT,
} from "@/lib/agent-identity";
import { ClientTypePill } from "@/components/facets/ClientTypePill";
import { TelemetrySourcePill } from "@/components/facets/TelemetrySourcePill";
import { SubAgentLostDot } from "@/components/facets/SubAgentRolePill";
import { RelationshipPill } from "@/components/facets/RelationshipPill";
import {
	ALL_ROW_HEIGHT_COLLAPSED,
	ALL_ROW_HEIGHT_EXPANDED,
	EVENT_CIRCLE_SIZE,
} from "@/lib/constants";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { OSIcon } from "@/components/ui/OSIcon";
import { OrchestrationIcon } from "@/components/ui/OrchestrationIcon";
import { EventNode } from "./EventNode";
import { RunBracket, RunLine } from "./RunBracket";
import { AgentStatusBadge } from "./AgentStatusBadge";
import {
	useSessionEvents,
	attachmentsCache,
	eventsCache,
	fullHistoryLoaded,
} from "@/hooks/useSessionEvents";
import { useEventsCacheEpoch } from "@/lib/events-cache-epoch";
import {
	laneAt,
	laneCentrePct,
	laneGeometry,
	layoutRowLanes,
	runSegments,
	runsAtOnce,
	runsAtOnceShown,
	type RunSegment,
	type SegmentPlacement,
} from "@/lib/swimlane-lanes";
import { attachmentStartIds, isDiscoveryEvent, isEventVisible } from "@/lib/events";
import {
	CIRCLE_HOVER_SCALE,
	MARKER_TEXT_FONT_PX,
	MARKER_TEXT_LINE_CLEARANCE_PX,
	MARKER_TEXT_STACK_GAP_PX,
	markerText,
	measureMarkerText,
	placeMarkerLabels,
	type MarkerTextRow,
} from "@/lib/run-lane-layout";
import { useShowDiscoveryEvents } from "@/lib/discoveryEventsPref";
import { ClaudeCodeLogo } from "@/components/ui/claude-code-logo";
import { ErrorBoundary, ErrorNotice } from "@/components/ui/error-boundary";
import { useFleetStore } from "@/store/fleet";
import { getProvider, type Provider } from "@/lib/models";

// Per-agent state ordinal. Maximum across the agent's runs picks
// the badge state shown at the right edge of the label strip:
// active > idle > stale > closed > lost. Mirrors the server-side
// ordering in api/internal/store/agents.go.
const STATE_ORDINAL: Record<string, number> = {
	active: 5,
	idle: 4,
	stale: 3,
	closed: 2,
	lost: 1,
};

type AgentState = "active" | "idle" | "stale" | "closed" | "lost" | "";

// Sessions carry a free-form ``context: Record<string, unknown>``.
// The label-strip's OS / orchestration icons render only when the
// most-recent session reported a string for that key.
function readContextString(
	session: Session | null,
	key: string,
): string | null {
	if (!session?.context) return null;
	const v = session.context[key];
	return typeof v === "string" && v.length > 0 ? v : null;
}

export interface SwimLaneProps {
	flavor: string;
	/** Human-readable label for the row. When absent (legacy data
	 *  without an agent name), falls back to rendering ``flavor``
	 *  directly. */
	agentName?: string;
	/** Client_type, surfaced as a small pill beside the label. */
	clientType?: ClientTypeT;
	/** The agent's ``telemetry`` (its latest session's
	 *  ``context.telemetry``); ``"otlp"`` adds the OTel source pill
	 *  after the client pill. */
	telemetry?: string;
	/** Agent_type — coding / production — surfaced as a muted badge
	 *  next to the pill. */
	agentType?: string;
	sessions: Session[];
	scale: ScaleTime<number, number>;
	onSessionClick: (sessionId: string, eventId?: string, event?: AgentEvent) => void;
	/**
	 * Width of the event-circles area in pixels. The full row width is
	 * leftPanelWidth + timelineWidth. The right (event circles) panel
	 * is sized exactly to this value so xScale.range = [0, timelineWidth]
	 * and circles cannot escape into adjacent layout space.
	 */
	timelineWidth: number;
	/**
	 * Current resizable width of the left label panel. Flows from
	 * Timeline.tsx's useState into every SwimLane so drag updates on
	 * the Flavors header row resize every row in lockstep.
	 */
	leftPanelWidth: number;
	activeFilter?: string | null;
	sessionVersions?: Record<string, number>;
	/**
	 * Set of session IDs that match the active CONTEXT sidebar filter.
	 * null = no filters active, every session is fully visible.
	 * Sessions not in the set render at opacity 0.15 with
	 * pointer-events: none.
	 */
	matchingSessionIds?: Set<string> | null;
	/**
	 * Invoked when the user clicks the always-on relationship pill
	 * (parent or child). The argument is the target agent_id; the
	 * caller scrolls that agent's swimlane row into view. Optional
	 * so legacy callers without sub-agent awareness still mount the
	 * component without a navigation handler.
	 */
	onScrollToAgent?: (agentId: string) => void;
	/**
	 * Row topology, drives the ``data-topology`` attribute on the row
	 * container. ``"child"`` activates the indent + bg-tint styling
	 * defined in globals.css via the ``[data-topology="child"]``
	 * selector. Defaults to ``"root"``.
	 */
	topology?: "root" | "child";
	/**
	 * Opens the per-agent swimlane modal for this agent (the argument is
	 * the agent_id). With it, a row whose agent has two or more runs at
	 * once shows the runs chip under its status badge; without it (the
	 * modal's own rows) there is no chip.
	 */
	onExpandRuns?: (agentId: string) => void;
}

const ROW_HEIGHT = 48;

/** The label strip's padding at each side of a root row. */
export const ROW_LABEL_PADDING_PX = 12;

/** A sub-agent row's label padding at its left: it sits 16 px further
 *  in than its parent's, under the parent's name (the same 28 px as the
 *  ``[data-topology="child"] .swimlane-row-label`` rule in globals.css,
 *  which this inline value overrides). */
export const CHILD_ROW_LABEL_PADDING_PX = 28;

// The runs chip under the status badge: tall enough for its 10 px
// text, short enough that it and the badge (16 px) stack inside the
// 48 px row with room above and below.
const RUNS_CHIP_HEIGHT_PX = 16;
// Space between the status badge and the runs chip under it.
const RUNS_CHIP_GAP_PX = 2;
// The chip's text, the size of the row's other small labels (the
// agent-type badge), and its icon, a pixel smaller so the widest label
// fits (below).
const RUNS_CHIP_FONT_PX = 10;
const RUNS_CHIP_ICON_PX = 9;
// The chip's horizontal padding and the space between its icon and its
// text: the least that keeps them apart and off its border, so the
// widest label, "9+ runs" (7 characters of 10 px GeistMono, about 45 px,
// 63.5 px in all), fits the 88 px badge column with the column's 12 px
// padding at each side.
const RUNS_CHIP_PADDING_X_PX = 3;
const RUNS_CHIP_ICON_GAP_PX = 2;
// The 3 px corner radius of the dashboard's other small inline chips
// (the time-range buttons, the Live feed's type pill).
const RUNS_CHIP_RADIUS_PX = 3;
// The chip's tint and border: the accent pill the topology pill draws
// (TopologyCell), so the two accent chips read as one family. Hovered,
// the border turns full accent; the tint stays, so the text keeps its
// contrast.
// The agent drawer's "Open in swimlane" draws them too when it names
// the runs at once.
export const RUNS_CHIP_TINT = "color-mix(in srgb, var(--accent) 15%, transparent)";
export const RUNS_CHIP_BORDER = "color-mix(in srgb, var(--accent) 40%, transparent)";

// Reserved zone at the strip's right edge for the absolutely-
// positioned AgentStatusBadge wrapper. The wrapper itself sits at
// ``right: 0`` and is removed from flex flow; without an explicit
// padding-right on the strip's content, a wide topology pill in
// the flex flow can land past the badge wrapper's left edge and
// the badge no longer reads as the rightmost element. T49 pins
// that contract via getBoundingClientRect x-positions. The 88 px
// number = 12px left padding + ~50-60px badge content +
// 12px right padding + a couple of pixels of breathing room.
const BADGE_RESERVED_ZONE_PX = 88;

// A run's segments, kept per session row and recomputed only when the
// row object or the run's cached events change (both are replaced, never
// mutated, on every update).
const segmentsCache = new WeakMap<
	Session,
	{ events: readonly AgentEvent[] | undefined; segments: RunSegment[] }
>();

export function segmentsFor(
	session: Session,
	events: readonly AgentEvent[] | undefined,
): RunSegment[] {
	const hit = segmentsCache.get(session);
	if (hit && hit.events === events) return hit.segments;
	const segments = runSegments(session, events);
	segmentsCache.set(session, { events, segments });
	return segments;
}

/**
 * Split a sub-agent's name into the part it shares with its parent
 * and its ``/{role}`` suffix. The plugin names a sub-agent
 * ``{parent}/{role}``, so the role is the only part that differs from
 * the parent's row and the part worth keeping readable. Returns null
 * (render the name as one text) without a role, when the name does not
 * end in ``/{role}``, or when nothing precedes the suffix.
 */
export function splitRoleSuffix(
	name: string,
	role: string | null | undefined,
): { head: string; role: string } | null {
	if (!role) return null;
	const suffix = `/${role}`;
	if (name.length <= suffix.length || !name.endsWith(suffix)) return null;
	return { head: name.slice(0, -suffix.length), role: suffix };
}

/**
 * CSS custom property a swimlane host sets to the colour its rows sit
 * on, so a child row's label can paint that colour opaquely. Fleet
 * rows sit on the page's ``--bg`` (the fallback); the per-agent
 * swimlane modal's rows sit on its ``--surface`` and set it there.
 */
export const SWIMLANE_LABEL_BACKDROP_VAR = "--swimlane-label-backdrop";

// One layer of the child-row tint (``--swimlane-row-child-bg``, a 6%
// overlay in both themes) as an image, so it can stack.
const CHILD_TINT_LAYER =
	"linear-gradient(var(--swimlane-row-child-bg), var(--swimlane-row-child-bg))";

// The child row's 2 px accent line at its left edge, the same as the
// ``box-shadow: inset 2px 0 0 var(--accent)`` globals.css draws on the
// row, which an opaque label would otherwise cover.
const CHILD_ACCENT_LAYER = "linear-gradient(to right, var(--accent) 2px, transparent 2px)";

/**
 * Opaque background for a child row's sticky label. The row's tint is
 * translucent, so a label that only inherited it let event circles
 * scrolled underneath show through. This rebuilds, top to bottom, what
 * the label showed at rest: its own inherited tint, the row's accent
 * line, the row's tint, and the colour the row sits on. The result is
 * the same colour, but nothing scrolled under it shows.
 */
export const CHILD_LABEL_BACKGROUND = `${CHILD_TINT_LAYER}, ${CHILD_ACCENT_LAYER}, ${CHILD_TINT_LAYER}, var(${SWIMLANE_LABEL_BACKDROP_VAR}, var(--bg))`;

// Shared single-line truncation styles for the two parts of a split
// sub-agent name.
const NAME_PART_TRUNCATE: React.CSSProperties = {
	overflow: "hidden",
	textOverflow: "ellipsis",
	whiteSpace: "nowrap",
};

export interface AgentLabelStripProps {
	flavor: string;
	agentName?: string;
	clientType?: ClientTypeT;
	telemetry?: string;
	agentType?: string;
	sessions: Session[];
	leftPanelWidth: number;
	onScrollToAgent?: (agentId: string) => void;
	topology?: "root" | "child";
	/** Drawn under the status badge in the badge column: the runs chip. */
	badgeExtra?: React.ReactNode;
	/** The strip's width; ``leftPanelWidth`` by default. The per-agent
	 *  modal's run-lanes heading spans the visible row. */
	width?: number;
	/** Draw the status badge right after the pills, in the strip's flow,
	 *  rather than pinned at its right edge: the wide heading strip, whose
	 *  right edge is far from the name. */
	inlineBadge?: boolean;
}

/**
 * A swimlane row's label strip: the agent's name, pills, icons and
 * rolled-up status badge, sticky at the row's left edge. The Fleet row
 * draws it at the row's height; the per-agent modal's run lanes draw it
 * as the heading above an agent's lanes.
 */
export function AgentLabelStrip({
	flavor,
	agentName,
	clientType,
	telemetry,
	agentType,
	sessions,
	leftPanelWidth,
	onScrollToAgent,
	topology = "root",
	badgeExtra,
	width,
	inlineBadge = false,
}: AgentLabelStripProps) {
	// Derive the always-on relationship pill from the same session-
	// linkage scan used elsewhere, so the swimlane stays in lock-step.
	// ``flavor`` is the agent_id (the swimlane row keys by agent).
	const fleetFlavors = useFleetStore((s) => s.flavors);
	const relationship = useMemo(() => {
		return deriveRelationship(flavor, sessions, fleetFlavors);
	}, [flavor, sessions, fleetFlavors]);

	// Surfaces a sub-agent whose latest run ended in ``lost`` state
	// as a red dot on the row label. See findLostSubAgent for the
	// recency rule; the unit tests for that helper live in
	// tests/unit/SwimLane-lost-dot-recency.test.ts.
	const lostSubAgent = useMemo(() => findLostSubAgent(sessions), [sessions]);

	// Per-agent rolled-up state: max ordinal across all runs.
	// Drives AgentStatusBadge at the right edge of the label strip.
	const agentState: AgentState = useMemo(() => {
		let bestState: AgentState = "";
		let bestOrd = 0;
		for (const s of sessions) {
			const ord = STATE_ORDINAL[s.state] ?? 0;
			if (ord > bestOrd) {
				bestOrd = ord;
				bestState = s.state as AgentState;
			}
		}
		return bestState;
	}, [sessions]);

	// Most-recent session for the agent — drives the provider / OS /
	// orchestration icons in the label strip. Per-event provider
	// logos on the event circles below carry the granular per-call
	// attribution; the label-strip icon answers "what does this
	// agent look like right now."
	const mostRecentSession = useMemo<Session | null>(() => {
		if (sessions.length === 0) return null;
		let best: Session | null = null;
		let bestMs = -Infinity;
		for (const s of sessions) {
			const ms = new Date(s.started_at).getTime();
			if (ms > bestMs) {
				bestMs = ms;
				best = s;
			}
		}
		return best;
	}, [sessions]);

	const providerName = useMemo<Provider | null>(() => {
		const model = mostRecentSession?.model ?? null;
		if (!model) return null;
		const p = getProvider(model);
		return p === "other" ? null : p;
	}, [mostRecentSession]);

	const osName = readContextString(mostRecentSession, "os");
	const orchestration = readContextString(mostRecentSession, "orchestration");

	// A sub-agent row's name splits into the head it shares with the
	// parent and its ``/{role}`` suffix, taking the role of the most
	// recent run (the same run the label-strip icons describe).
	const displayName = agentName ?? flavor;
	const nameParts = splitRoleSuffix(displayName, mostRecentSession?.agent_role);

	// The left panel, sticky so it stays pinned during horizontal
	// scroll. Width tracks the resizable leftPanelWidth state owned by
	// Timeline.tsx. The ``swimlane-row-label`` class is the indent target
	// for ``[data-topology="child"]`` rows; the CSS rule lives in
	// globals.css so the same class works for swimlane + Events page
	// sub-rows.
	return (
		<div
			className="swimlane-row-label flex h-full items-center gap-2"
			style={{
				width: width ?? leftPanelWidth,
				flexShrink: 0,
				// Background lives on the row container via the
				// ``[data-topology="..."]`` CSS rules; pulling the
				// surface colour through ``inherit`` keeps the
				// sticky panel matching the row tint (otherwise
				// the panel pin-fights with the row's child tint
				// and a thin seam of var(--surface) shows under
				// horizontal scroll). A root row's ``--surface``
				// is opaque; a child row's tint is not, so its
				// label paints the same look opaquely (see
				// CHILD_LABEL_BACKGROUND) and circles scrolled
				// under it stay hidden.
				background: topology === "child" ? CHILD_LABEL_BACKGROUND : "inherit",
				// The label column's edge; the wide heading strip spans the
				// row and has none.
				borderRight: inlineBadge ? undefined : "1px solid var(--border)",
				position: "sticky",
				left: 0,
				zIndex: 3,
				overflow: "hidden",
				// Replaces Tailwind's ``px-3`` so the right padding
				// reserves room for the absolutely-positioned
				// AgentStatusBadge (see ``BADGE_RESERVED_ZONE_PX``).
				// Flex pills inside the strip stop before the
				// badge zone instead of overlapping it, so the
				// badge always reads as the rightmost element on
				// the row (T49 contract).
				//
				// Inline ``paddingLeft`` MUST branch on topology
				// because an inline style beats any selector
				// (including the ``[data-topology="child"]
				// .swimlane-row-label { padding-left: 28px }``
				// rule in globals.css). Setting a flat 12 px
				// here would silently kill the child-row indent
				// (a regression once shipped where child swimlanes
				// rendered flush with parents instead of 16 px
				// inset under the parent's left edge). Mirrors
				// the same inline-override pattern AgentTableRow
				// used before the shared table primitive.
				paddingLeft: topology === "child" ? CHILD_ROW_LABEL_PADDING_PX : ROW_LABEL_PADDING_PX,
				paddingRight: inlineBadge ? ROW_LABEL_PADDING_PX : BADGE_RESERVED_ZONE_PX,
			}}
		>
			{(clientType === ClientType.ClaudeCode || flavor === "claude-code") && (
				<ClaudeCodeLogo size={14} className="shrink-0" />
			)}
			{/* Agent name — primary label. The row's ``flavor``
			    prop carries the agent_id (the swimlane keys rows
			    by agent — see SwimLaneProps). Clicking it sets
			    the ``?agent_drawer=`` URL param, which the
			    app-level AgentDrawerHost reads to open this
			    agent's drawer inline — no route change, the
			    Fleet view stays mounted underneath.
			    Ellipsis-truncates at any width with an
			    always-on native ``title`` tooltip carrying the
			    full name, so a hover always reveals the
			    complete value — even when the text fits. The
			    ellipsis styles live on the link itself (not a
			    nested TruncatedText) because the user-facing
			    contract is "the link clips with an ellipsis";
			    keeping the styles on the named test-id element
			    makes the computed-style assertion in T92
			    point at the same element a designer would
			    inspect.

			    The ``minWidth: "3rem"`` floor (~6 chars + the
			    ellipsis glyph at 13 px) is the contract that
			    the name never collapses to zero. ``min-w-0``
			    on a flex item lets the browser shrink the
			    element below its content's intrinsic width;
			    without an explicit floor, the trailing
			    ``shrink-0`` pills + icons + status badge would
			    claim every available pixel and the name link
			    would collapse to 0 at the 200 px panel floor.
			    The 3-rem floor flips the precedence: as the
			    column narrows the trailing siblings clip
			    against the parent's ``overflow: hidden``
			    boundary BEFORE the name shrinks below
			    readability.

			    A sub-agent name (``{parent}/{role}``) renders
			    as two spans in a flex link: the head gives
			    way first and ellipsis-truncates, and the
			    ``/{role}`` suffix keeps its full width until
			    it fills the whole link (then it truncates
			    too). The suffix takes no shrink share at all:
			    flex hands every shrinkable item a slice of the
			    overflow, and a fraction of a pixel is already
			    enough for the browser to draw ``/wor…``. */}
			<Link
				to={{ search: `agent_drawer=${encodeURIComponent(flavor)}` }}
				data-testid="swimlane-agent-name-link"
				title={displayName}
				// A split name's two flex items read with a space
				// between them; name the link exactly instead.
				aria-label={nameParts ? displayName : undefined}
				className="block text-[13px] font-medium"
				style={{
					color: "var(--text)",
					textDecoration: "none",
					flex: "0 1 auto",
					minWidth: "3rem",
					whiteSpace: "nowrap",
					overflow: "hidden",
					textOverflow: "ellipsis",
					display: nameParts ? "flex" : undefined,
				}}
			>
				{nameParts ? (
					<>
						<span
							data-testid="swimlane-agent-name-head"
							style={{
								...NAME_PART_TRUNCATE,
								flexGrow: 0,
								flexShrink: 1,
								flexBasis: "auto",
								minWidth: 0,
							}}
						>
							{nameParts.head}
						</span>
						<span
							data-testid="swimlane-agent-name-role"
							style={{
								...NAME_PART_TRUNCATE,
								flexGrow: 0,
								flexShrink: 0,
								flexBasis: "auto",
								maxWidth: "100%",
							}}
						>
							{nameParts.role}
						</span>
					</>
				) : (
					displayName
				)}
			</Link>
			{clientType && (
				<ClientTypePill
					clientType={clientType}
					size="compact"
					testId="swimlane-client-type-pill"
				/>
			)}
			<TelemetrySourcePill
				telemetry={telemetry}
				clientType={clientType}
				testId="swimlane-telemetry-source-pill"
			/>
			{agentType && (
				<span
					className="shrink-0 font-mono text-[10px] uppercase tracking-wide"
					// The secondary shade is too faint on a child row's tint.
					style={{ color: topology === "child" ? "var(--text)" : "var(--muted-text)" }}
					data-testid="swimlane-agent-type-badge"
				>
					{agentType}
				</span>
			)}
			{providerName && (
				<ProviderLogo
					provider={providerName}
					size={14}
					className="shrink-0"
				/>
			)}
			{osName && <OSIcon os={osName} size={14} className="shrink-0" />}
			{orchestration && (
				<OrchestrationIcon
					orchestration={orchestration}
					size={14}
					className="shrink-0"
				/>
			)}
			{relationship.mode === "child" && (
				<RelationshipPill
					mode="child"
					parentName={relationship.parentName}
					// The pill names the parent, which the row's
					// indent under it already shows (for a plugin
					// sub-agent it also repeats the head of the
					// row's own name), so it gives way before the
					// name does.
					shrinkable
					testId="swimlane-relationship-pill"
					onClick={
						onScrollToAgent && relationship.parentAgentId
							? () => onScrollToAgent(relationship.parentAgentId!)
							: undefined
					}
				/>
			)}
			{relationship.mode === "parent" && relationship.childCount > 0 && (
				<RelationshipPill
					mode="parent"
					childCount={relationship.childCount}
					testId="swimlane-relationship-pill"
					onClick={
						onScrollToAgent && relationship.firstChildAgentId
							? () => onScrollToAgent(relationship.firstChildAgentId!)
							: undefined
					}
				/>
			)}
			{lostSubAgent && (
				<SubAgentLostDot
					role={lostSubAgent.role}
					sessionIdSuffix={lostSubAgent.sessionIdSuffix}
					testId="swimlane-sub-agent-lost-dot"
				/>
			)}
			{/* Badge is absolutely positioned at the label strip's
			    right edge so it always reads as a fully visible
			    anchor even when the strip's flex content (name
			    + pills + icons + topology pill) overflows the
			    strip width — an in-flex ``ml-auto``
			    placement would let a wide topology pill push the badge
			    past the strip's right edge, where
			    ``overflow: hidden`` either clipped it entirely
			    or left it crowded by the first event circle in
			    the timeline panel. The wrapper has NO own
			    background. Two reasons: (1) ``--surface`` /
			    ``--swimlane-row-child-bg`` are
			    semi-transparent overlays on top of the page
			    bg, so painting the same value here would stack
			    on top of the row's already-painted layer and
			    show as a visibly brighter rectangle (12%
			    effective opacity over 6%); (2) the label
			    strip's ``overflow: hidden`` already clips any
			    overflowing flex sibling at the strip's right
			    edge — the wrapper sits flush against that
			    edge, so an opaque occluder is unnecessary. */}
			{inlineBadge ? (
				<AgentStatusBadge state={agentState} align="inline" />
			) : (
			<div
				data-testid="swimlane-badge-wrapper"
				style={{
					position: "absolute",
					top: 0,
					right: 0,
					bottom: 0,
					paddingLeft: ROW_LABEL_PADDING_PX,
					paddingRight: ROW_LABEL_PADDING_PX,
					display: "flex",
					// A column, so the runs chip stacks under the badge
					// and takes no width from the name.
					flexDirection: "column",
					alignItems: "flex-end",
					justifyContent: "center",
					gap: RUNS_CHIP_GAP_PX,
					zIndex: 4,
				}}
			>
				<AgentStatusBadge state={agentState} />
				{badgeExtra}
			</div>
			)}
		</div>
	);
}

/**
 * The runs chip under a Fleet row's status badge: how many of the
 * agent's runs ran at once in the window, and a button that opens the
 * per-agent swimlane modal, where each run has its own lane.
 */
function RunsChip({ count, onClick }: { count: number; onClick: () => void }) {
	const label = `${count} runs at once: expand in swimlane`;
	// Past nine "9+", so the label fits the badge column.
	const shown = runsAtOnceShown(count);
	return (
		<button
			type="button"
			data-testid="swimlane-runs-chip"
			data-run-count={count}
			aria-label={label}
			title={label}
			onClick={(e) => {
				e.stopPropagation();
				onClick();
			}}
			className="inline-flex shrink-0 cursor-pointer items-center border border-solid border-(--runs-chip-border) font-mono hover:border-(--accent) focus-visible:outline-solid focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-(--accent)"
			style={
				{
					height: RUNS_CHIP_HEIGHT_PX,
					gap: RUNS_CHIP_ICON_GAP_PX,
					padding: `0 ${RUNS_CHIP_PADDING_X_PX}px`,
					fontSize: RUNS_CHIP_FONT_PX,
					lineHeight: 1,
					borderRadius: RUNS_CHIP_RADIUS_PX,
					"--runs-chip-border": RUNS_CHIP_BORDER,
					background: RUNS_CHIP_TINT,
					// The text in the status badge's label colour: the accent
					// foreground on the accent tint falls under 4.5:1 in the
					// light theme. The icon keeps the accent.
					color: "var(--text)",
					whiteSpace: "nowrap",
				} as React.CSSProperties
			}
		>
			<Maximize2
				size={RUNS_CHIP_ICON_PX}
				aria-hidden="true"
				style={{ color: "var(--topology-pill-fg)" }}
			/>
			{shown} runs
		</button>
	);
}

function SwimLaneComponent({
	flavor,
	agentName,
	clientType,
	telemetry,
	agentType,
	sessions,
	scale,
	onSessionClick,
	timelineWidth,
	leftPanelWidth,
	activeFilter,
	sessionVersions,
	matchingSessionIds = null,
	onScrollToAgent,
	topology = "root",
	onExpandRuns,
}: SwimLaneProps) {
	// Run lanes: where each of the row's runs ran (its segments, from
	// the run's session_start / session_end events the page holds), in
	// which lane of the row, where each glyph sits so none covers
	// another, and where each run line runs. Recomputed when the row's
	// runs, the window, or the events cache change; the cache epoch
	// catches a run's own history fetch, which lands without
	// re-rendering the row.
	const cacheEpoch = useEventsCacheEpoch();
	const [domainStart, domainEnd] = scale.domain();
	const d0 = domainStart?.getTime() ?? 0;
	const d1 = domainEnd?.getTime() ?? 0;
	const runLayout = useMemo(() => {
		const segments = sessions.flatMap((s) =>
			segmentsFor(s, eventsCache.get(s.session_id)),
		);
		return layoutRowLanes({
			segments,
			d0,
			d1,
			toX: (ms) => scale(new Date(ms)),
			// The panel's overflow clips at 0 and timelineWidth; the
			// scale itself is inset inside them (see Timeline.tsx).
			visibleLeft: 0,
			visibleRight: timelineWidth,
		});
		// ``scale`` is a function of d0, d1 and timelineWidth, and
		// ``cacheEpoch`` stands for the eventsCache reads.
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [sessions, cacheEpoch, d0, d1, timelineWidth]);
	const sessionById = useMemo(
		() => new Map(sessions.map((s) => [s.session_id, s])),
		[sessions],
	);
	// Each run's segments in view with their lanes, which its circles
	// read to find their lane.
	const placementsBySession = useMemo(() => {
		const out = new Map<string, SegmentPlacement[]>();
		for (const placement of runLayout.placements) {
			const list = out.get(placement.segment.sessionId) ?? [];
			list.push(placement);
			out.set(placement.segment.sessionId, list);
		}
		return out;
	}, [runLayout]);
	const onGlyphClick = useCallback(
		(sessionId: string) => onSessionClick(sessionId),
		[onSessionClick],
	);

	// The run a mark on this row is hovered or focused for (circle,
	// glyph or line: each carries ``data-session-id``), so its run lines
	// rise to full opacity. Only a split row draws lines, so a one-line
	// row never updates it.
	const [pointerRun, setPointerRun] = useState<string | null>(null);
	const [focusRun, setFocusRun] = useState<string | null>(null);
	const hasLines = runLayout.lines.length > 0;
	const onMarkOver = useCallback(
		(e: React.MouseEvent<HTMLDivElement>) => {
			if (!hasLines) return;
			const run =
				(e.target as HTMLElement).closest?.("[data-session-id]")?.getAttribute("data-session-id") ??
				null;
			setPointerRun((prev) => (prev === run ? prev : run));
		},
		[hasLines],
	);
	const onMarkLeave = useCallback(() => setPointerRun(null), []);
	const onMarkFocus = useCallback(
		(e: React.FocusEvent<HTMLDivElement>) => {
			if (!hasLines) return;
			setFocusRun(e.target.getAttribute("data-session-id"));
		},
		[hasLines],
	);
	const onMarkBlur = useCallback(() => setFocusRun(null), []);
	const litRun = pointerRun ?? focusRun;
	// A row split into run lanes (two or more runs at once) shows the
	// chip that opens the per-agent modal, where each run has its own
	// lane. The split decides whether it shows; the count of runs at
	// once is only its number.
	const expandRuns = useCallback(() => onExpandRuns?.(flavor), [onExpandRuns, flavor]);
	const runsCount = runsAtOnce(runLayout);
	const runsChip =
		onExpandRuns && runsCount !== null ? <RunsChip count={runsCount} onClick={expandRuns} /> : null;

	return (
		<div
			data-agent-id={flavor}
			data-topology={topology}
			data-lane-count={runLayout.laneCount}
			data-lane-overflow={runLayout.overflow ? "true" : undefined}
			data-testid={`swimlane-agent-row-${agentName ?? flavor}`}
			className="flex w-full items-stretch border-b"
			style={{
				borderColor: "var(--border-subtle)",
				height: ROW_HEIGHT,
				// Background lives in the CSS rules for
				// ``[data-topology="root"]`` and
				// ``[data-topology="child"]`` so the child-row tint
				// can override the root surface colour. An inline
				// ``background: var(--surface)`` here would beat the
				// data-attribute selector by specificity and the
				// child rows would render the same colour as root.
			}}
		>
			<AgentLabelStrip
				flavor={flavor}
				agentName={agentName}
				clientType={clientType}
				telemetry={telemetry}
				agentType={agentType}
				sessions={sessions}
				leftPanelWidth={leftPanelWidth}
				onScrollToAgent={onScrollToAgent}
				topology={topology}
				badgeExtra={runsChip}
			/>

			{/* Right panel — aggregated events + run boundary brackets.
			    Sized to exactly timelineWidth so xScale.range =
			    [0, timelineWidth] and circles cannot escape into
			    adjacent layout. overflow: hidden clips any visual that
			    would otherwise leak into the next row. */}
			<div
				className="relative h-full flex items-center px-1"
				data-testid="swimlane-timeline-panel"
				style={{
					width: timelineWidth,
					flexShrink: 0,
					overflow: "hidden",
				}}
			>
				{/* Inner positioned wrapper over the whole panel.
				    Circles, run glyphs and run lines sit at their
				    time's x on the Timeline's scale, which is inset
				    from both panel edges (half a circle plus a
				    buffer), so the oldest mark clears the
				    AgentStatusBadge and one at NOW sits whole
				    inside the panel; Timeline.tsx's grid overlay
				    draws the now line through it. */}
				<div
					data-testid="swimlane-timeline-inset"
					onMouseOver={onMarkOver}
					onMouseLeave={onMarkLeave}
					onFocus={onMarkFocus}
					onBlur={onMarkBlur}
					style={{
						position: "absolute",
						top: 0,
						right: 0,
						bottom: 0,
						left: 0,
					}}
				>
					<AggregatedSwimLane
						sessions={sessions}
						scale={scale}
						onSessionClick={onSessionClick}
						flavor={flavor}
						activeFilter={activeFilter}
						sessionVersions={sessionVersions}
						matchingSessionIds={matchingSessionIds}
						laneCount={runLayout.laneCount}
						placementsBySession={placementsBySession}
					/>
					{/* Run lines join each run's marks along its lane on a
					    split row, under the circles and glyphs. */}
					{runLayout.lines.map((line) => {
						const session = sessionById.get(line.segment.sessionId);
						return session ? (
							<RunLine
								key={line.key}
								line={line}
								session={session}
								highlighted={litRun === line.segment.sessionId}
								onClick={onGlyphClick}
							/>
						) : null;
					})}
					{/* Run glyphs overlay the event circles: a ▶ and a ■ at
					    each segment's start and end in the window, on the
					    row's top edge or on their lane's centre, in
					    lane-then-left order so Tab follows the picture. */}
					{runLayout.glyphs.map((glyph) => {
						const session = sessionById.get(glyph.segment.sessionId);
						return session ? (
							<RunBracket
								key={glyph.key}
								glyph={glyph}
								session={session}
								onClick={onGlyphClick}
							/>
						) : null;
					})}
				</div>
			</div>
		</div>
	);
}

export const SwimLane = memo(SwimLaneComponent, (prev, next) => {
	if (prev.flavor !== next.flavor) return false;
	if (prev.agentName !== next.agentName) return false;
	if (prev.clientType !== next.clientType) return false;
	if (prev.telemetry !== next.telemetry) return false;
	if (prev.agentType !== next.agentType) return false;
	if (prev.topology !== next.topology) return false;
	if (prev.sessions !== next.sessions) return false;
	if (prev.activeFilter !== next.activeFilter) return false;
	if (prev.timelineWidth !== next.timelineWidth) return false;
	if (prev.leftPanelWidth !== next.leftPanelWidth) return false;
	if (prev.matchingSessionIds !== next.matchingSessionIds) return false;
	if (prev.sessionVersions !== next.sessionVersions) return false;
	if (prev.onSessionClick !== next.onSessionClick) return false;
	if (prev.onScrollToAgent !== next.onScrollToAgent) return false;
	if (prev.onExpandRuns !== next.onExpandRuns) return false;
	// Shallow scale comparison: identical domain bounds reuse memo.
	const prevDomain = prev.scale.domain();
	const nextDomain = next.scale.domain();
	const prevStart = prevDomain[0];
	const prevEnd = prevDomain[1];
	const nextStart = nextDomain[0];
	const nextEnd = nextDomain[1];
	if (!prevStart || !prevEnd || !nextStart || !nextEnd) return false;
	const domainDeltaEnd = Math.abs(nextEnd.getTime() - prevEnd.getTime());
	const domainDeltaStart = Math.abs(nextStart.getTime() - prevStart.getTime());
	if (domainDeltaEnd < 1000 && domainDeltaStart < 1000) return true;
	return false;
});

/**
 * Aggregate "ALL" row that sits above the per-agent rows. Renders a
 * single collapsible lane whose event circles are merged from every
 * session across every agent, so operators get a fleet-wide view of
 * activity without scanning each row.
 *
 * Default state is collapsed — the row reduces to a thin toggle
 * bar (``ALL_ROW_HEIGHT_COLLAPSED``, matching the AGENTS section
 * header height directly below) carrying a chevron + "All"
 * label. Clicking the toggle expands the row to
 * ``ALL_ROW_HEIGHT_EXPANDED`` with the pulse-line of aggregated
 * event circles; the preference persists to localStorage via
 * ``persistAllRowCollapsed`` so the operator's choice survives
 * reloads. Once the ``/agents`` page exists as a dedicated
 * fleet-overview surface, the pulse line is redundant for most
 * operators — hiding it by default keeps the swimlane dense
 * without removing the affordance.
 *
 * Unlike SwimLane, this row:
 *   - has no label-strip pills, no status badge, no run brackets
 *   - is shorter than a per-agent row (expanded =
 *     ``ALL_ROW_HEIGHT_EXPANDED``; collapsed =
 *     ``ALL_ROW_HEIGHT_COLLAPSED``) to signal "summary, not an
 *     agent"
 *   - is NOT affected by the CONTEXT sidebar filter (always shows
 *     everything — it's a fleet-wide overview)
 *   - DOES respect the event-type filter bar, like SwimLane does,
 *     because dimming filtered event types is a per-circle concern
 *     handled inside EventNode via ``isVisible``
 */
interface AllSwimLaneProps {
	flavors: { flavor: string; sessions: Session[] }[];
	scale: ScaleTime<number, number>;
	onSessionClick: (sessionId: string, eventId?: string, event?: AgentEvent) => void;
	timelineWidth: number;
	leftPanelWidth: number;
	activeFilter?: string | null;
	sessionVersions?: Record<string, number>;
	/**
	 * Whether the ALL row is in collapsed (toggle-bar-only) mode.
	 * Owned by Timeline.tsx via ``useAllRowCollapsed`` so the
	 * preference is shared with any future second consumer through
	 * localStorage + a same-tab CustomEvent. Default is collapsed.
	 */
	collapsed: boolean;
	/**
	 * Fires when the operator clicks the toggle button. Timeline.tsx
	 * persists the negated value via ``persistAllRowCollapsed``;
	 * this prop intentionally takes no argument so the consumer
	 * decides the next state (and persists it) in one place.
	 */
	onToggle: () => void;
}

function AllSwimLaneComponent({
	flavors,
	scale,
	onSessionClick,
	timelineWidth,
	leftPanelWidth,
	activeFilter,
	sessionVersions,
	collapsed,
	onToggle,
}: AllSwimLaneProps) {
	const rowHeight = collapsed
		? ALL_ROW_HEIGHT_COLLAPSED
		: ALL_ROW_HEIGHT_EXPANDED;
	return (
		<div
			data-testid="swimlane-all"
			data-collapsed={collapsed ? "true" : "false"}
			style={{
				display: "flex",
				alignItems: "center",
				height: rowHeight,
				borderBottom: "1px solid var(--border-subtle)",
				background: "var(--bg)",
			}}
		>
			<div
				style={{
					width: leftPanelWidth,
					flexShrink: 0,
					height: "100%",
					background: "var(--surface)",
					borderRight: "1px solid var(--border)",
					position: "sticky",
					left: 0,
					zIndex: 3,
					display: "flex",
					alignItems: "center",
					paddingLeft: 8,
				}}
			>
				<button
					type="button"
					data-testid="swimlane-all-toggle"
					aria-expanded={!collapsed}
					aria-label={collapsed ? "Expand ALL row" : "Collapse ALL row"}
					onClick={onToggle}
					className="flex h-full cursor-pointer items-center gap-1.5 border-0 bg-transparent p-0 focus-visible:outline-solid focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-(--accent)"
					style={{
						color: "var(--muted-text)",
						fontFamily: "var(--font-ui)",
					}}
				>
					<ChevronRight
						size={12}
						aria-hidden="true"
						style={{
							transition: "transform 0.15s",
							transform: collapsed ? "rotate(0deg)" : "rotate(90deg)",
						}}
					/>
					<span
						data-testid="swimlane-all-label"
						style={{
							fontSize: 10,
							fontWeight: 700,
							letterSpacing: "0.08em",
							textTransform: "uppercase",
						}}
					>
						All
					</span>
				</button>
			</div>
			{!collapsed && (
				<div
					data-testid="swimlane-all-pulse"
					className="relative flex items-center px-1"
					style={{
						width: timelineWidth,
						flexShrink: 0,
						height: "100%",
						overflow: "hidden",
					}}
				>
					{/* Same wrapper and scale as the agent rows, so a
					    given time sits at the same x on every row. */}
					<div
						data-testid="swimlane-timeline-inset"
						style={{
							position: "absolute",
							top: 0,
							right: 0,
							bottom: 0,
							left: 0,
						}}
					>
						<ErrorBoundary
							resetKey={activeFilter ?? null}
							fallback={(error) => <ErrorNotice kind="row" className="h-full px-3" {...error} />}
						>
							{flavors.flatMap((f) =>
								f.sessions.map((session) => (
									<AggregatedSessionEvents
										key={`${f.flavor}:${session.session_id}`}
										session={session}
										scale={scale}
										onSessionClick={onSessionClick}
										flavor={f.flavor}
										activeFilter={activeFilter}
										version={sessionVersions?.[session.session_id] ?? 0}
									/>
								)),
							)}
						</ErrorBoundary>
					</div>
				</div>
			)}
		</div>
	);
}

export const AllSwimLane = memo(AllSwimLaneComponent, (prev, next) => {
	if (prev.flavors !== next.flavors) return false;
	if (prev.activeFilter !== next.activeFilter) return false;
	if (prev.sessionVersions !== next.sessionVersions) return false;
	if (prev.timelineWidth !== next.timelineWidth) return false;
	if (prev.leftPanelWidth !== next.leftPanelWidth) return false;
	if (prev.onSessionClick !== next.onSessionClick) return false;
	if (prev.collapsed !== next.collapsed) return false;
	if (prev.onToggle !== next.onToggle) return false;
	const nextDomain = next.scale.domain();
	const prevDomain = prev.scale.domain();
	const nextStart = nextDomain[0];
	const nextEnd = nextDomain[1];
	const prevStart = prevDomain[0];
	const prevEnd = prevDomain[1];
	if (!nextStart || !nextEnd || !prevStart || !prevEnd) return false;
	const domainDeltaEnd = Math.abs(nextEnd.getTime() - prevEnd.getTime());
	const domainDeltaStart = Math.abs(nextStart.getTime() - prevStart.getTime());
	if (domainDeltaEnd < 1000 && domainDeltaStart < 1000) return true;
	return false;
});

/** Aggregated event circles (``EVENT_CIRCLE_SIZE``) from all sessions of an agent. */
function AggregatedSwimLane({
	sessions,
	scale,
	onSessionClick,
	flavor,
	activeFilter,
	sessionVersions,
	matchingSessionIds,
	laneCount,
	placementsBySession,
}: {
	sessions: Session[];
	scale: ScaleTime<number, number>;
	onSessionClick: (sessionId: string, eventId?: string, event?: AgentEvent) => void;
	flavor: string;
	activeFilter?: string | null;
	sessionVersions?: Record<string, number>;
	matchingSessionIds?: Set<string> | null;
	laneCount: number;
	placementsBySession: Map<string, SegmentPlacement[]>;
}) {
	return (
		<div className="relative h-full w-full">
			{sessions.map((session) => (
				<AggregatedSessionEvents
					key={session.session_id}
					session={session}
					scale={scale}
					onSessionClick={onSessionClick}
					flavor={flavor}
					activeFilter={activeFilter}
					version={sessionVersions?.[session.session_id] ?? 0}
					matchingSessionIds={matchingSessionIds}
					laneCount={laneCount}
					placements={placementsBySession.get(session.session_id)}
				/>
			))}
		</div>
	);
}

// A run that has no segment in view keeps one stable empty list, so its
// circles' memo does not see a new value every render.
const NO_PLACEMENTS: readonly SegmentPlacement[] = [];

/** The top of a marker text on ``row``, around a circle ``circleSize``
 *  across centred on the lane: beside it, its bottom just above the run
 *  line, so the line does not strike it; above or below it, clear of the
 *  circle at its hover scale. */
function markerTextTop(row: MarkerTextRow, circleSize: number): string {
	const hoverHalf = (circleSize * CIRCLE_HOVER_SCALE) / 2;
	if (row === "above") {
		return `calc(50% - ${hoverHalf + MARKER_TEXT_STACK_GAP_PX + MARKER_TEXT_FONT_PX}px)`;
	}
	if (row === "below") return `calc(50% + ${hoverHalf + MARKER_TEXT_STACK_GAP_PX}px)`;
	return `calc(50% - ${MARKER_TEXT_FONT_PX + MARKER_TEXT_LINE_CLEARANCE_PX}px)`;
}

/**
 * The event circles of one run. On a Fleet agent row they sit on the
 * run's lane (``laneCount`` and ``placements``); on the ALL row on its
 * centre line. The per-agent modal's run lanes draw one run per lane at
 * ``size`` with ``iconSize``, and with ``markerTextRange`` set, the short
 * text by each circle that ``placeMarkerLabels`` keeps inside that
 * visible range of the panel, beside the circle or, on a lane
 * ``laneHeight`` tall enough, above and below it.
 */
export function AggregatedSessionEvents({
	session,
	scale,
	onSessionClick,
	flavor,
	activeFilter,
	version = 0,
	matchingSessionIds,
	laneCount,
	placements = NO_PLACEMENTS,
	size,
	iconSize,
	markerTextRange,
	laneHeight,
	runModel,
	linkedEventId = null,
}: {
	session: Session;
	scale: ScaleTime<number, number>;
	onSessionClick: (sessionId: string, eventId?: string, event?: AgentEvent) => void;
	flavor: string;
	activeFilter?: string | null;
	version?: number;
	matchingSessionIds?: Set<string> | null;
	/** The agent row's lane count; absent on the ALL row, whose
	 *  circles sit on its centre line at full size. */
	laneCount?: number;
	/** The run's segments in view with their lanes (agent rows only). */
	placements?: readonly SegmentPlacement[];
	/** The circle size, overriding the lane table's. */
	size?: number;
	/** The circle's icon size, for a ``size`` the lane table lacks. */
	iconSize?: number;
	/** Draw marker text, kept inside this range of the panel: the part
	 *  of it the scroll viewport shows, up to "now". */
	markerTextRange?: { left: number; right: number };
	/** The lane's height, which decides whether texts stack. */
	laneHeight?: number;
	/** The run's model, which its lane label shows: an LLM call on it
	 *  carries no text. */
	runModel?: string | null;
	/** The event whose Live feed row is hovered (the per-agent modal):
	 *  its circle carries the linked ring. */
	linkedEventId?: string | null;
}) {
	const split = laneCount !== undefined && laneCount > 1;
	const circleSize =
		size ?? (laneCount === undefined ? EVENT_CIRCLE_SIZE : laneGeometry(laneCount).circle);
	const isActive = session.state === "active";
	const { events } = useSessionEvents(session.session_id, isActive, version);
	const [showDiscovery] = useShowDiscoveryEvents();

	// Honour the active CONTEXT facet filter: sessions not in the
	// matching set render at low opacity and ignore pointer events.
	const matches =
		matchingSessionIds === null || matchingSessionIds === undefined
			? true
			: matchingSessionIds.has(session.session_id);

	// Clip events to the current scale domain before building nodes.
	// useSessionEvents caches every event ever fetched, so without
	// this filter a 50-agent fleet at a 1-minute view could render
	// thousands of off-canvas EventNodes that still cost full style
	// recalc.
	const nodes = useMemo(() => {
		const [domainStart, domainEnd] = scale.domain();
		if (!domainStart || !domainEnd) return [];
		const startMs = domainStart.getTime();
		const endMs = domainEnd.getTime();
		const attachIds = attachmentStartIds(
			events,
			attachmentsCache.get(session.session_id),
			fullHistoryLoaded.has(session.session_id),
		);
		return events
			.filter((event) => {
				const t = new Date(event.occurred_at).getTime();
				return t >= startMs && t <= endMs;
			})
			.map((event) => ({
				id: event.id,
				lane: laneAt(placements, new Date(event.occurred_at).getTime()),
				x: scale(new Date(event.occurred_at)),
				eventType: event.event_type,
				model: event.model,
				toolName: event.tool_name,
				tokensTotal: event.tokens_total,
				latencyMs: event.latency_ms,
				occurredAt: event.occurred_at,
				directiveName: event.payload?.directive_name,
				directiveStatus: event.payload?.directive_status,
				isAttachment: attachIds.has(event.id),
			}));
		// ``attachments`` is intentionally omitted from the dep array;
		// its identity flips on every parent render and adding it
		// thrashes the memo. The single field we read from it is a
		// function of ``events`` and stable reference equality of the
		// entries, so events-as-dep is sufficient.
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [events, scale, session.session_id, version, placements]);

	const isShown = useCallback(
		(eventType: string) =>
			isEventVisible(eventType, activeFilter) &&
			(showDiscovery || !isDiscoveryEvent(eventType)),
		[activeFilter, showDiscovery],
	);

	// The marker texts that fit, among the circles drawn: a hidden
	// circle neither carries text nor blocks one.
	const textLeft = markerTextRange?.left;
	const textRight = markerTextRange?.right;
	const markerLabels = useMemo(() => {
		if (textLeft === undefined || textRight === undefined) return null;
		const markers = nodes
			.filter((node) => isShown(node.eventType))
			.map((node) => ({ id: node.id, x: node.x, text: markerText(node, runModel) }));
		return placeMarkerLabels(markers, {
			circleSize,
			left: textLeft,
			right: textRight,
			laneHeight,
			measure: measureMarkerText,
		});
	}, [nodes, isShown, circleSize, textLeft, textRight, laneHeight, runModel]);

	return (
		<div
			style={{
				opacity: matches ? 1 : 0.15,
				pointerEvents: matches ? "auto" : "none",
				position: "absolute",
				inset: 0,
			}}
		>
			{nodes.map((node) => (
				<EventNode
					key={node.id}
					x={node.x}
					eventType={node.eventType}
					sessionId={session.session_id}
					flavor={flavor}
					model={node.model}
					toolName={node.toolName}
					tokensTotal={node.tokensTotal}
					latencyMs={node.latencyMs}
					occurredAt={node.occurredAt}
					eventId={node.id}
					directiveName={node.directiveName}
					directiveStatus={node.directiveStatus}
					onClick={(eid) => {
						const fullEvent = events.find((e) => e.id === eid);
						onSessionClick(session.session_id, eid, fullEvent);
					}}
					size={circleSize}
					iconSize={iconSize}
					linked={linkedEventId !== null && node.id === linkedEventId}
					lane={laneCount === undefined ? undefined : node.lane}
					centrePct={split ? laneCentrePct(node.lane, laneCount) : undefined}
					isVisible={isShown(node.eventType)}
					isAttachment={node.isAttachment}
				/>
			))}
			{markerLabels &&
				[...markerLabels].map(([eventId, label]) => (
					<span
						key={`${eventId}:text`}
						data-testid="swimlane-marker-text"
						// Not ``data-event-id``, which names the circle.
						data-marker-for={eventId}
						data-marker-row={label.row}
						// The circle's tooltip carries the same name; the text
						// is a visual aid, and takes no pointer input, so a
						// hover or click reaches the circle as before.
						aria-hidden="true"
						style={{
							position: "absolute",
							left: label.left,
							top: markerTextTop(label.row, circleSize),
							fontFamily: "var(--font-mono)",
							fontSize: MARKER_TEXT_FONT_PX,
							lineHeight: 1,
							// Its colour is the lane's panel's (RunLanes).
							whiteSpace: "nowrap",
							pointerEvents: "none",
							zIndex: 2,
						}}
					>
						{label.text}
					</span>
				))}
		</div>
	);
}
