/**
 * Agent identity enums.
 *
 * Const-object "enum" pattern (not TS ``enum``) so the runtime emits
 * no helper objects and the literal values are preserved byte-for-
 * byte on the wire -- the sensor, plugin, and Go ingestion API all
 * compare against the raw strings "claude_code", "flightdeck_sensor",
 * "coding", "production". Any new consumer imports these constants
 * instead of spelling the literal string so a typo surfaces at
 * compile time rather than as a silent API 400.
 *
 * Helpers at the bottom of the file are the narrowing type-guards
 * for each enum; consumers use them when converting wire strings
 * (e.g. a query param or a response body) into the typed form.
 */

import { entryFor } from "./entry-for";

/** Every ``client_type`` value the API accepts: the client type
 *  registry, mirrored from ``contracts/client_types.json`` (a unit test
 *  pins this copy to it). Only the Claude Code plugin and the Python
 *  sensor send events today; the other values are reserved for planned
 *  integrations (GitHub issues labelled ``roadmap``). */
export const ClientType = {
  ClaudeCode: "claude_code",
  FlightdeckSensor: "flightdeck_sensor",
  ClaudeAgentSdk: "claude_agent_sdk",
  Codex: "codex",
  Copilot: "copilot",
  OpenCode: "opencode",
  GeminiCli: "gemini_cli",
  Cursor: "cursor",
  Otlp: "otlp",
} as const;
export type ClientType = (typeof ClientType)[keyof typeof ClientType];

export const AgentType = {
  Coding: "coding",
  Production: "production",
} as const;
export type AgentType = (typeof AgentType)[keyof typeof AgentType];

export const CLIENT_TYPE_VALUES: readonly ClientType[] =
  Object.values(ClientType);
export const AGENT_TYPE_VALUES: readonly AgentType[] = Object.values(AgentType);

export function isClientType(value: unknown): value is ClientType {
  return (
    typeof value === "string" &&
    (CLIENT_TYPE_VALUES as readonly string[]).includes(value)
  );
}

export function isAgentType(value: unknown): value is AgentType {
  return (
    typeof value === "string" &&
    (AGENT_TYPE_VALUES as readonly string[]).includes(value)
  );
}

/** One client type's registry entry: its display label and the
 *  defaults the system applies when a session does not state its own
 *  (ARCHITECTURE.md, "Client type registry"). */
export interface ClientTypeMeta {
  label: string;
  /** The ``agent_type`` the client sends in normal use. Ingestion does
   *  not enforce the pairing; the Fleet anomaly check and the test
   *  fixtures assert it. */
  agentType: AgentType;
  /** Whether a session of this type can act on a directive when its
   *  ``session_start`` does not say. */
  supportsDirectives: boolean;
  /** The billing mode the worker stores for a call that arrives
   *  without one. */
  billingMode: "metered" | "subscription" | "local";
  /** Whether the client runs custom directive handlers (the sensor's
   *  ``@directive`` functions). A client can act on stop or budget
   *  directives without running custom handlers: the Claude Code
   *  plugin and the Agent SDK interceptor answer a custom directive
   *  with an error result, so the dashboard offers custom directives
   *  only to types where this is true. */
  runsCustomDirectives: boolean;
  /** Whether the worker redacts a failed tool call's error text on a
   *  capture-off session for this type. */
  stripsToolErrorText: boolean;
}

export const CLIENT_TYPE_META: Record<ClientType, ClientTypeMeta> = {
  [ClientType.ClaudeCode]: { label: "Claude Code", agentType: AgentType.Coding, supportsDirectives: false, billingMode: "subscription", runsCustomDirectives: false, stripsToolErrorText: true },
  [ClientType.FlightdeckSensor]: { label: "Sensor", agentType: AgentType.Production, supportsDirectives: true, billingMode: "metered", runsCustomDirectives: true, stripsToolErrorText: false },
  [ClientType.ClaudeAgentSdk]: { label: "Claude Agent SDK", agentType: AgentType.Production, supportsDirectives: true, billingMode: "metered", runsCustomDirectives: false, stripsToolErrorText: false },
  [ClientType.Codex]: { label: "Codex CLI", agentType: AgentType.Coding, supportsDirectives: false, billingMode: "subscription", runsCustomDirectives: false, stripsToolErrorText: true },
  [ClientType.Copilot]: { label: "GitHub Copilot", agentType: AgentType.Coding, supportsDirectives: false, billingMode: "subscription", runsCustomDirectives: false, stripsToolErrorText: true },
  [ClientType.OpenCode]: { label: "OpenCode", agentType: AgentType.Coding, supportsDirectives: false, billingMode: "metered", runsCustomDirectives: false, stripsToolErrorText: true },
  [ClientType.GeminiCli]: { label: "Gemini CLI", agentType: AgentType.Coding, supportsDirectives: false, billingMode: "metered", runsCustomDirectives: false, stripsToolErrorText: true },
  [ClientType.Cursor]: { label: "Cursor", agentType: AgentType.Coding, supportsDirectives: false, billingMode: "subscription", runsCustomDirectives: false, stripsToolErrorText: true },
  [ClientType.Otlp]: { label: "OpenTelemetry", agentType: AgentType.Production, supportsDirectives: false, billingMode: "metered", runsCustomDirectives: false, stripsToolErrorText: true },
};

/**
 * Canonical visible labels for ``client_type`` used everywhere a
 * client_type renders (Fleet swimlane pill, Fleet sidebar pill,
 * AgentTable client column, Investigate AGENT facet pill, the
 * Claude-Code session-drawer badge). Single source of truth for the
 * vocabulary — every label-rendering site imports from here so the
 * Fleet view and the Investigate view never disagree on what to
 * call a client_type. The pill component renders the value through
 * ``text-transform: uppercase`` so the on-screen result is
 * ``CLAUDE CODE`` / ``SENSOR``.
 */
export const CLIENT_TYPE_LABEL = Object.fromEntries(
  CLIENT_TYPE_VALUES.map((c) => [c, CLIENT_TYPE_META[c].label]),
) as Record<ClientType, string>;

/**
 * Colour treatment for the ``client_type`` pill.
 *
 * Rationale for the current assignments:
 *
 *   claude_code         → ``--claude-code`` (amber). Matches the
 *                         CLAUDE_CODE_ICON / Anthropic brand colour
 *                         already used by the provider logo in
 *                         components/ui/provider-icons.ts. The
 *                         CODING AGENT badge owns violet
 *                         (``--primary``) as the ``agent_type`` cue,
 *                         so letting the client pill own its own
 *                         brand colour prevents the two pills reading
 *                         as one blob when they render side-by-side.
 *
 *   flightdeck_sensor   → ``--chart-openai`` (cyan). A neutral
 *                         compute colour since the generic Python
 *                         sensor is vendor-agnostic; matches the
 *                         analytics provider palette rather than any
 *                         SDK brand.
 *
 *   claude_agent_sdk    → indigo, opencode → green, otlp → yellow:
 *                         hues no other client type has, each far
 *                         from the rest in both themes. Indigo keeps
 *                         an Agent SDK run apart from Claude Code's
 *                         amber, and green stands beside the violet
 *                         CODING badge that OpenCode's rows carry. The
 *                         tint and the border are an event type's hue
 *                         and the label is that hue's badge text,
 *                         since the hue itself is too faint as text in
 *                         one theme or both. The tint is mixed into
 *                         ``--surface``, so the label reads at 5.6:1 or
 *                         better in both themes whatever row the pill
 *                         sits in.
 *
 *   every other type    → the muted ``--text-secondary`` treatment:
 *                         ``codex``, ``copilot``, ``gemini_cli`` and
 *                         ``cursor`` have no emitter yet, so they
 *                         render only once a client sends them.
 *
 * Adding a new client in the future means adding an entry here. Use
 * existing theme tokens rather than raw hex so dark/light theme
 * parity is free; if a token does not exist yet, introduce it in
 * ``themes.css`` and reference it here so all downstream consumers
 * pick up the new colour in one place.
 */
export interface ClientTypeColor {
  /** Background tint for the pill. Matches the ``--*-glow`` pattern. */
  bg: string;
  /** Foreground text colour. Matches a solid brand/accent token. */
  fg: string;
  /** Border colour. Typically the same token as ``fg`` at full opacity. */
  border: string;
}

/** The muted pill treatment for a client type that no client sends yet. */
const RESERVED_CLIENT_COLOR: ClientTypeColor = {
  bg: "color-mix(in srgb, var(--text-secondary) 14%, transparent)",
  fg: "var(--text-secondary)",
  border: "color-mix(in srgb, var(--text-secondary) 32%, transparent)",
};

/** A pill in the hue ``token``, its label in ``text``, that hue's shade for
 *  text on its tint. The tint is mixed into the surface colour, not laid
 *  over the row: a sub-agent's row is tinted itself, and the label of a
 *  translucent pill would fall under 4.5:1 there. */
function tintedPill(token: string, text: string): ClientTypeColor {
  return {
    bg: `color-mix(in srgb, ${token} 15%, var(--surface))`,
    fg: text,
    border: `color-mix(in srgb, ${token} 35%, transparent)`,
  };
}

export const CLIENT_TYPE_COLOR: Record<ClientType, ClientTypeColor> = {
  [ClientType.ClaudeCode]: {
    bg: "color-mix(in srgb, var(--claude-code) 15%, transparent)",
    fg: "var(--claude-code)",
    border: "color-mix(in srgb, var(--claude-code) 35%, transparent)",
  },
  [ClientType.FlightdeckSensor]: {
    bg: "color-mix(in srgb, var(--chart-openai) 15%, transparent)",
    fg: "var(--chart-openai)",
    border: "color-mix(in srgb, var(--chart-openai) 35%, transparent)",
  },
  [ClientType.ClaudeAgentSdk]: tintedPill("var(--event-llm)", "var(--event-llm-badge-text)"),
  [ClientType.Codex]: RESERVED_CLIENT_COLOR,
  [ClientType.Copilot]: RESERVED_CLIENT_COLOR,
  [ClientType.OpenCode]: tintedPill("var(--success)", "var(--success-badge-text)"),
  [ClientType.GeminiCli]: RESERVED_CLIENT_COLOR,
  [ClientType.Cursor]: RESERVED_CLIENT_COLOR,
  [ClientType.Otlp]: tintedPill("var(--warning)", "var(--warning-badge-text)"),
};

/**
 * Canonical visible labels for the `agent_type` badge (`coding` /
 * `production`) rendered beside an agent_name in the Fleet swimlane
 * label strip and the Events table. Kept beside the enum so a future
 * agent_type forces the caller to supply its label.
 */
export const AGENT_TYPE_LABEL: Record<AgentType, string> = {
  [AgentType.Coding]: "Coding",
  [AgentType.Production]: "Production",
};

/**
 * Colour treatment for the `agent_type` badge, reusing the
 * `ClientTypeColor` shape so the badge renders as a member of the
 * same pill family as `ClientTypePill`.
 *
 *   coding      → `--primary` (violet). Matches the existing
 *                 CodingAgentBadge, which the agent-identity colour
 *                 notes already reserve violet for as the agent_type
 *                 cue. The special, observer-only category gets the
 *                 accented treatment so it catches the eye.
 *   production  → a neutral muted treatment built from
 *                 `--text-secondary`. Production is the expected
 *                 default; a quiet badge keeps the row legible
 *                 ("information-rich without clutter") while still
 *                 reading as a badge rather than plain text.
 *
 * Uses existing theme tokens only — no `themes.css` change — so
 * dark/light parity is free.
 */
export const AGENT_TYPE_COLOR: Record<AgentType, ClientTypeColor> = {
  [AgentType.Coding]: {
    bg: "color-mix(in srgb, var(--primary) 15%, transparent)",
    fg: "var(--primary)",
    border: "color-mix(in srgb, var(--primary) 35%, transparent)",
  },
  [AgentType.Production]: {
    bg: "color-mix(in srgb, var(--text-secondary) 14%, transparent)",
    fg: "var(--text-secondary)",
    border: "color-mix(in srgb, var(--text-secondary) 32%, transparent)",
  },
};

/**
 * How a session's events reached Flightdeck, read from its
 * ``context.telemetry`` (and, for an agent, from its latest session's,
 * which the agent rows carry as ``telemetry``). Ingestion stamps
 * ``otlp`` on every session it builds from an OpenTelemetry export; a
 * session a hook plugin or the sensor reports carries none. A Claude
 * Code session therefore reads as "Claude Code via OpenTelemetry" or
 * "Claude Code via plugin". The value names the transport, not the
 * client: an OTLP-reported Claude Code session keeps ``client_type``
 * ``claude_code`` and that type's defaults.
 */
export const TELEMETRY_OTLP = "otlp";

/** Display name of the OpenTelemetry source in labels and tooltips. */
export const OTLP_SOURCE_LABEL = "OpenTelemetry";

/** Text of the source pill (CSS-uppercased to ``OTEL``). */
export const OTLP_SOURCE_PILL_TEXT = "OTel";

/** What an OTLP source means for the operator, in the pill's tooltip
 *  and accessible name and the run drawer's source label: no channel
 *  runs back to the agent. */
export const OBSERVE_ONLY_NOTE = "observe only, no directives reach it";

/** The run drawer's tooltip on "via OpenTelemetry". */
export const OTLP_SOURCE_DESCRIPTION = `Reported by Claude Code's OpenTelemetry exporter: ${OBSERVE_ONLY_NOTE}`;

/** True when a ``telemetry`` value (a session's ``context.telemetry``
 *  or an agent row's ``telemetry``) marks an OpenTelemetry source. */
export function isOtlpTelemetry(value: unknown): boolean {
  return value === TELEMETRY_OTLP;
}

/** True when the session was reported over OpenTelemetry. */
export function isOtlpSession(session: {
  context?: Record<string, unknown> | null;
}): boolean {
  return isOtlpTelemetry(session.context?.telemetry);
}

/**
 * Display names of the agent frameworks whose OpenTelemetry GenAI
 * telemetry ingestion maps, keyed by the framework label it stamps on
 * the session (``sessions.framework`` and the label part of
 * ``context.frameworks[0]``). ARCHITECTURE.md > OTLP ingest > GenAI
 * dialect lists them.
 */
export const OTLP_FRAMEWORK_NAMES: Readonly<Record<string, string>> = {
  pydantic_ai: "Pydantic AI",
  strands: "Strands Agents",
  openai_agents: "OpenAI Agents",
  google_adk: "Google ADK",
};

/**
 * The display name of a framework label, given bare (``pydantic_ai``)
 * or with its version (``pydantic_ai/2.64.0``, the
 * ``context.frameworks`` form): the name ``OTLP_FRAMEWORK_NAMES``
 * gives it, else the label itself, so a framework added to ingestion
 * before the dashboard learns its name still reads. Null for an empty
 * or non-string value.
 */
export function otlpFrameworkName(framework: unknown): string | null {
  if (typeof framework !== "string") return null;
  const label = framework.split("/")[0]?.trim() ?? "";
  if (!label) return null;
  return entryFor(OTLP_FRAMEWORK_NAMES, label) ?? label;
}

/** The version part of a ``context.frameworks`` entry
 *  (``pydantic_ai/2.64.0`` -> ``2.64.0``); null when it has none. */
export function frameworkVersion(framework: unknown): string | null {
  if (typeof framework !== "string") return null;
  const slash = framework.indexOf("/");
  const version = slash >= 0 ? framework.slice(slash + 1).trim() : "";
  return version || null;
}

/**
 * The client and the way it reports, as one phrase:
 * ``Claude Code via OpenTelemetry`` for an OTLP-reported session,
 * ``Claude Code via plugin`` for the Claude Code plugin, and the bare
 * registry label for every other client (the sensor and the Agent SDK
 * interceptor have one way to report). A session of the generic
 * ``otlp`` client type, an agent framework's GenAI telemetry, is named
 * after its framework when one is given (``Pydantic AI via
 * OpenTelemetry``). Null when the client type is outside the registry
 * and the source is not OTLP.
 */
export function clientSourceLabel(
  clientType: string | null | undefined,
  telemetry: unknown,
  framework?: unknown,
): string | null {
  const label = isClientType(clientType)
    ? CLIENT_TYPE_META[clientType].label
    : null;
  if (isOtlpTelemetry(telemetry)) {
    if (label && clientType !== ClientType.Otlp) {
      return `${label} via ${OTLP_SOURCE_LABEL}`;
    }
    // The generic ``otlp`` client type is itself OpenTelemetry, and an
    // unknown client has no name: both read as their framework, else
    // as the source alone.
    const name = otlpFrameworkName(framework);
    return name
      ? `${name} via ${OTLP_SOURCE_LABEL}`
      : `Reported via ${OTLP_SOURCE_LABEL}`;
  }
  if (clientType === ClientType.ClaudeCode) return `${label} via plugin`;
  return label;
}

/** The run drawer's tooltip on "via OpenTelemetry" for a session an
 *  agent framework's GenAI instrumentation reported. */
export function otlpFrameworkSourceDescription(framework: unknown): string {
  const name = otlpFrameworkName(framework);
  return name
    ? `Reported by ${name}'s OpenTelemetry instrumentation: ${OBSERVE_ONLY_NOTE}`
    : `Reported over ${OTLP_SOURCE_LABEL}: ${OBSERVE_ONLY_NOTE}`;
}

/** The OTel source pill's colour: the muted treatment the reserved
 *  client types use, so the pill reads as a qualifier of the client
 *  pill beside it rather than as a second brand. */
export const TELEMETRY_SOURCE_COLOR: ClientTypeColor = RESERVED_CLIENT_COLOR;
