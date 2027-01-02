import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { useState } from "react";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { SessionDrawer, tabContentView } from "@/components/session/SessionDrawer";
import { SUCCESS_MESSAGE_DISPLAY_MS } from "@/lib/constants";
import type { CustomDirective } from "@/lib/types";
import { TEXT_SAFE_FLOOR, THEMES, labelRatio, readThemeTokens } from "./support/theme-contrast";

// Base session data
const baseSession = {
  session_id: "s1-abcdef-1234",
  flavor: "test-agent",
  agent_type: "production",
  host: "worker-1",
  framework: null,
  model: "claude-sonnet-4-20250514",
  state: "active" as const,
  started_at: "2026-04-07T10:00:00Z",
  last_seen_at: "2026-04-07T10:05:00Z",
  ended_at: null,
  tokens_used: 5000,
  token_limit: null,
  has_pending_directive: false,
  warn_at_pct: null,
  degrade_at_pct: null,
  degrade_to: null,
  block_at_pct: null,
};

const baseEvents = [
  { id: "e1", session_id: "s1", flavor: "test", event_type: "session_start" as const, model: null, tokens_input: null, tokens_output: null, tokens_total: null, latency_ms: null, tool_name: null, has_content: false, occurred_at: "2026-04-07T10:00:00Z" },
  { id: "e2", session_id: "s1", flavor: "test", event_type: "post_call" as const, model: "claude-sonnet-4-20250514", tokens_input: 100, tokens_output: 50, tokens_total: 150, latency_ms: 1200, tool_name: null, has_content: false, occurred_at: "2026-04-07T10:01:00Z" },
];

const eventsWithContent = [
  ...baseEvents,
  { id: "e3", session_id: "s1", flavor: "test", event_type: "post_call" as const, model: "claude-sonnet-4-20250514", tokens_input: 200, tokens_output: 100, tokens_total: 300, latency_ms: 800, tool_name: null, has_content: true, occurred_at: "2026-04-07T10:02:00Z" },
];

const toolEvent = { id: "e4", session_id: "s1", flavor: "test", event_type: "tool_call" as const, model: null, tokens_input: null, tokens_output: null, tokens_total: null, latency_ms: null, tool_name: "web_search", has_content: false, occurred_at: "2026-04-07T10:03:00Z" };

const warnEvent = { id: "e5", session_id: "s1", flavor: "test", event_type: "policy_warn" as const, model: null, tokens_input: null, tokens_output: null, tokens_total: null, latency_ms: null, tool_name: null, has_content: false, occurred_at: "2026-04-07T10:04:00Z" };

let mockSessionOverride: Record<string, unknown> = {};
let mockEventsOverride: typeof baseEvents | null = null;
let mockCustomDirectives: CustomDirective[] = [];
let mockAttachments: string[] = [];
let mockOutdated = false;

vi.mock("@/hooks/useSession", () => ({
  useSession: (id: string | null) => {
    if (!id) return { data: null, loading: false, error: null };
    return {
      data: {
        session: { ...baseSession, ...mockSessionOverride },
        events: mockEventsOverride ?? baseEvents,
        attachments: mockAttachments,
      },
      loading: false,
      error: null,
      outdated: mockOutdated,
    };
  },
  // Drawer's pill-change handler calls invalidateSessionCache
  // before re-fetching; the mock just needs to be a no-op so the
  // drawer code path runs without a "not exported" module error.
  invalidateSessionCache: vi.fn(),
}));

// Mock the fleet store so SessionDrawer's `customDirectives` lookup
// returns the per-test list. The zustand selector shape is a
// function that receives the state and returns a slice.
vi.mock("@/store/fleet", () => ({
  useFleetStore: Object.assign(
    (selector: (state: unknown) => unknown) =>
      selector({
        customDirectives: mockCustomDirectives,
        shuttingDown: new Set<string>(),
        markShuttingDown: () => {},
      }),
    // The drawer subscribes for live mcp_server_attached events; the
    // mocked store never emits, so subscribing is a no-op.
    { subscribe: () => () => {} },
  ),
}));

vi.mock("@/lib/api", () => ({
  createDirective: vi.fn(() => Promise.resolve({ id: "dir-1" })),
  fetchEventContent: vi.fn(() => Promise.resolve(null)),
  triggerCustomDirective: vi.fn(() => Promise.resolve()),
  // Default: no older events. Pagination tests below reassign
  // this mock per case to exercise the merge-and-sort logic.
  fetchOlderEvents: vi.fn(() =>
    Promise.resolve({ events: [], total: 0, limit: 50, offset: 0, has_more: false }),
  ),
  // SessionDrawer probes for child sessions to gate the
  // Sub-agents tab. Default mock returns an empty list so the tab
  // hides; tests covering the sub-agent surface re-mock per case.
  fetchSessions: vi.fn(() =>
    Promise.resolve({ sessions: [], total: 0, limit: 1, offset: 0, has_more: false }),
  ),
  // SubAgentsTab fetches the parent session via fetchSession when
  // a session is a child. Default to a "no parent found" stub so
  // legacy tests that don't seed sub-agent data still pass.
  fetchSession: vi.fn(() =>
    Promise.resolve({ session: null, events: [] }),
  ),
  resolveMCPPolicy: vi.fn(() => Promise.reject(new Error("no policy"))),
}));

import {
  createDirective,
  fetchEventContent,
  resolveMCPPolicy,
  triggerCustomDirective,
} from "@/lib/api";
const mockTriggerCustomDirective =
  triggerCustomDirective as ReturnType<typeof vi.fn>;
const mockFetchEventContent =
  fetchEventContent as ReturnType<typeof vi.fn>;

beforeEach(() => {
  mockSessionOverride = {};
  mockEventsOverride = null;
  mockCustomDirectives = [];
  mockAttachments = [];
  mockOutdated = false;
  vi.clearAllMocks();
});

describe("SessionDrawer", () => {
  it("is hidden when no session selected", () => {
    const { container } = render(
      <SessionDrawer sessionId={null} onClose={() => {}} />
    );
    expect(container.querySelector("[class*='fixed']")).not.toBeInTheDocument();
  });

  it("header shows session ID and state badge", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    // Session ID truncated to 12 chars
    expect(screen.getByText("s1-abcde")).toBeInTheDocument();
    // State badge
    expect(screen.getByText("active")).toBeInTheDocument();
  });

  it("metadata bar shows flavor and host with labels", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("session-metadata-bar")).toBeInTheDocument();
    // Labels above the always-rendered cells
    expect(screen.getByText("Agent")).toBeInTheDocument();
    expect(screen.getByText("Host")).toBeInTheDocument();
    expect(screen.getByText("Started")).toBeInTheDocument();
    expect(screen.getByText("Duration")).toBeInTheDocument();
    expect(screen.getByText("Tokens")).toBeInTheDocument();
    expect(screen.getByText("Model")).toBeInTheDocument();
    // Values
    expect(screen.getByText("test-agent")).toBeInTheDocument();
    expect(screen.getByText("worker-1")).toBeInTheDocument();
  });

  it("metadata OS cell renders OS icon + os/arch when context.os is present", () => {
    mockSessionOverride = {
      context: {
        os: "Darwin",
        arch: "arm64",
      },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByText("OS")).toBeInTheDocument();
    expect(screen.getByTestId("os-icon-darwin")).toBeInTheDocument();
    const osCell = screen.getByTestId("metadata-os");
    expect(osCell.textContent).toContain("Darwin");
    expect(osCell.textContent).toContain("arm64");
  });

  it("metadata Orchestration cell renders separately from OS", () => {
    mockSessionOverride = {
      context: {
        os: "Linux",
        arch: "x86_64",
        orchestration: "kubernetes",
      },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    // Both cells now exist side by side
    expect(screen.getByTestId("metadata-os")).toBeInTheDocument();
    expect(screen.getByTestId("metadata-orchestration")).toBeInTheDocument();
    expect(screen.getByText("Orchestration")).toBeInTheDocument();
    expect(screen.getByTestId("orch-icon-kubernetes")).toBeInTheDocument();
    const orchCell = screen.getByTestId("metadata-orchestration");
    expect(orchCell.textContent).toContain("Kubernetes");
  });

  it("metadata OS + Orchestration cells are omitted when context is missing", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    // No context on the mock session -> neither cell renders, so
    // callers can scan the metadata bar by cell presence.
    expect(screen.queryByTestId("metadata-os")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("metadata-orchestration"),
    ).not.toBeInTheDocument();
  });

  it("metadata Token cell renders the access token name when present", () => {
    mockSessionOverride = { token_name: "Staging K8s" };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("metadata-token-name")).toBeInTheDocument();
    expect(screen.getByText("Token")).toBeInTheDocument();
    expect(screen.getByText("Staging K8s")).toBeInTheDocument();
  });

  it("metadata Token cell is omitted when token_name is null", () => {
    // Sessions without a token name and tok_dev-opened sessions both carry
    // null token_name; the cell should not render a "—" placeholder.
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(
      screen.queryByTestId("metadata-token-name"),
    ).not.toBeInTheDocument();
  });

  it("metadata Model cell strips date suffix from model name", () => {
    mockSessionOverride = { model: "claude-haiku-4-5-20251001" };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByText("claude-haiku-4-5")).toBeInTheDocument();
    expect(screen.queryByText("claude-haiku-4-5-20251001")).not.toBeInTheDocument();
  });

  it("event row badge shows correct text per type", () => {
    mockEventsOverride = [
      ...baseEvents,
      toolEvent,
      warnEvent,
    ];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByText("START")).toBeInTheDocument();
    expect(screen.getByText("LLM CALL")).toBeInTheDocument();
    expect(screen.getByText("TOOL")).toBeInTheDocument();
    expect(screen.getByText("WARN")).toBeInTheDocument();
  });

  it("event row click expands and collapses", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    // Reversed: row[0]=post_call (LLM CALL), row[1]=session_start (START)
    fireEvent.click(rows[0]);
    // "Model" appears in BOTH the metadata bar header AND the
    // expanded event detail summary -- use getAllByText to assert at
    // least one is present (the expanded one bumps the count from
    // 1 → 2).
    expect(screen.getAllByText("Model").length).toBeGreaterThanOrEqual(2);
    fireEvent.click(rows[0]);
  });

  it("only one event expanded at a time", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    // Reversed: row[0]=post_call, row[1]=session_start
    fireEvent.click(rows[0]);
    expect(screen.getAllByText("Model").length).toBeGreaterThanOrEqual(2);
    fireEvent.click(rows[1]);
    expect(screen.getByText("Event")).toBeInTheDocument();
  });

  it("shows View Prompts link when event has content", () => {
    mockEventsOverride = eventsWithContent;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    // Reversed: row[0]=e3(has_content=true), row[1]=e2, row[2]=e1
    fireEvent.click(rows[0]);
    expect(screen.getByText("View Prompts →")).toBeInTheDocument();
  });

  it("hides View Prompts link when event has no content", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    // Reversed: row[0]=post_call (no content), row[1]=session_start
    fireEvent.click(rows[0]);
    expect(screen.queryByText("View Prompts →")).not.toBeInTheDocument();
  });

  it("View Prompts on an LLM CALL opens detail view directly for that event", async () => {
    // Supersedes Fix C (03792f5), which landed users on the list
    // with the row highlighted. Supervisor redirected the UX: a
    // user drilling from a specific Timeline row wants that row's
    // detail, not a list stop that includes it. PromptsTab already
    // had a selectedEventId branch rendering PromptViewer; the
    // fix flips handleViewPrompts to set selectedEventId directly.
    mockEventsOverride = eventsWithContent;
    // Stub scrollIntoView -- jsdom doesn't implement it and the
    // useEffect in PromptsTab would otherwise crash the test run.
    Element.prototype.scrollIntoView = vi.fn();

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    // Reversed: row[0]=e3 (has_content=true, the target).
    fireEvent.click(rows[0]);
    fireEvent.click(screen.getByText("View Prompts →"));

    // Detail view rendered: "Back to event list" button present,
    // no prompts-row-* buttons (list is suppressed when
    // selectedEventId is set). PromptViewer kicked off a fetch
    // for the clicked event id.
    expect(screen.getByText("← Back to event list")).toBeInTheDocument();
    expect(screen.queryByTestId("prompts-row-e3")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(mockFetchEventContent).toHaveBeenCalledWith("e3");
    });
  });

  it("View Prompts on a tool_call opens detail view directly for that tool_call", async () => {
    // Same contract for tool_call events, which carry content when
    // the plugin captures tool inputs (see PromptsTab's
    // contentEvents filter -- post_call OR tool_call with
    // has_content).
    mockEventsOverride = [
      ...baseEvents,
      {
        id: "t1",
        session_id: "s1",
        flavor: "test",
        event_type: "tool_call" as const,
        model: null,
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        latency_ms: null,
        tool_name: "web_search",
        has_content: true,
        occurred_at: "2026-04-07T10:03:00Z",
      },
    ];
    Element.prototype.scrollIntoView = vi.fn();

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    // Reversed: row[0]=tool_call (the target).
    fireEvent.click(rows[0]);
    fireEvent.click(screen.getByText("View Prompts →"));

    expect(screen.getByText("← Back to event list")).toBeInTheDocument();
    expect(screen.queryByTestId("prompts-row-t1")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(mockFetchEventContent).toHaveBeenCalledWith("t1");
    });
  });

  it("Back from detail returns to list with focused row highlighted and scrolled", () => {
    // Preserves Fix C (03792f5) for the round-trip case: even
    // though we now skip the list on arrival, clicking Back must
    // still land on the list with the origin row highlighted and
    // scrolled into view, so the user can navigate from there.
    // Regression guard against clearing focusedPromptEventId when
    // onSelectEvent(null) fires.
    mockEventsOverride = eventsWithContent;
    const scrollSpy = vi.fn();
    Element.prototype.scrollIntoView = scrollSpy;

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    fireEvent.click(rows[0]);
    fireEvent.click(screen.getByText("View Prompts →"));
    // Detail view is on screen; now step back.
    fireEvent.click(screen.getByText("← Back to event list"));

    const focusRow = screen.getByTestId("prompts-row-e3");
    expect(focusRow.getAttribute("data-focused")).toBe("true");
    expect(focusRow.style.borderLeft).toContain("var(--accent)");
    expect(focusRow.style.background).toContain("var(--accent-glow)");

    // scrollIntoView was invoked on the focused list row once the
    // list remounted (PromptsTab useEffect re-runs when
    // selectedEventId transitions back to null).
    expect(scrollSpy).toHaveBeenCalled();
    const lastCall = scrollSpy.mock.calls.at(-1)!;
    expect(lastCall[0]).toMatchObject({ behavior: "smooth", block: "center" });
  });

  it("unfocused prompt rows have no highlight treatment after Back navigation", () => {
    // The focus CSS must be scoped to exactly one row. With the
    // new routing the user only sees the list after Back, so this
    // assertion now runs post-Back rather than post-View-Prompts.
    mockEventsOverride = [
      ...eventsWithContent,
      {
        id: "e6",
        session_id: "s1",
        flavor: "test",
        event_type: "post_call" as const,
        model: "claude-sonnet-4-20250514",
        tokens_input: 10,
        tokens_output: 5,
        tokens_total: 15,
        latency_ms: 100,
        tool_name: null,
        has_content: true,
        occurred_at: "2026-04-07T10:05:00Z",
      },
    ];
    Element.prototype.scrollIntoView = vi.fn();

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    // Reversed: row[0]=e6, row[1]=e3. Click into e3 → View Prompts
    // → Back, so the list view is the one we assert against.
    fireEvent.click(rows[1]);
    fireEvent.click(screen.getByText("View Prompts →"));
    fireEvent.click(screen.getByText("← Back to event list"));

    const focusRow = screen.getByTestId("prompts-row-e3");
    const otherRow = screen.getByTestId("prompts-row-e6");
    expect(focusRow.getAttribute("data-focused")).toBe("true");
    expect(otherRow.getAttribute("data-focused")).toBeNull();
    expect(otherRow.style.background).toBe("");
  });

  it("an embeddings-only run: the Prompts tab lists its calls, and View Prompts → then Back lands on its row", async () => {
    // A run whose only stored content is embeddings calls. The list
    // names each call (its EMBED badge and model), and the round trip
    // from the Timeline row comes back to that row, focused, not to
    // "No content was recorded for this run."
    const embed = (id: string, at: string) => ({
      id,
      session_id: "s1",
      flavor: "test",
      event_type: "embeddings" as const,
      model: "text-embedding-3-small",
      tokens_input: 12,
      tokens_output: null,
      tokens_total: 12,
      latency_ms: 300,
      tool_name: null,
      has_content: true,
      occurred_at: at,
    });
    mockEventsOverride = [baseEvents[0]!, embed("m1", "2026-04-07T10:01:00Z"), embed("m2", "2026-04-07T10:02:00Z")];
    Element.prototype.scrollIntoView = vi.fn();

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    expect(screen.queryByTestId("prompts-no-content-for-run")).toBeNull();
    // Newest first, as the Timeline lists them.
    const rows = Array.from(document.querySelectorAll('[data-testid^="prompts-row-"]'));
    expect(rows.map((r) => r.getAttribute("data-testid"))).toEqual(["prompts-row-m2", "prompts-row-m1"]);
    for (const row of rows) {
      expect(row).toHaveTextContent("EMBED");
      expect(row).toHaveTextContent("text-embedding-3-small");
    }

    fireEvent.click(screen.getByText("Timeline"));
    fireEvent.click(screen.getByTestId("embeddings-event-row-m1"));
    fireEvent.click(screen.getByText("View Prompts →"));
    expect(screen.getByText("← Back to event list")).toBeInTheDocument();
    await waitFor(() => {
      expect(mockFetchEventContent).toHaveBeenCalledWith("m1");
    });
    fireEvent.click(screen.getByText("← Back to event list"));
    expect(screen.getByTestId("prompts-row-m1").getAttribute("data-focused")).toBe("true");
    expect(screen.getByTestId("prompts-row-m2").getAttribute("data-focused")).toBeNull();
    expect(screen.queryByTestId("prompts-no-content-for-run")).toBeNull();
  });

  it("does not show kill button for closed session", () => {
    mockSessionOverride = { state: "closed" };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByText("Stop Agent")).not.toBeInTheDocument();
    expect(screen.queryByText("Shutdown pending")).not.toBeInTheDocument();
  });

  it("shows disabled button when pending directive", () => {
    mockSessionOverride = { state: "active", has_pending_directive: true };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const btn = screen.getByText("Shutdown pending");
    expect(btn).toBeInTheDocument();
    expect(btn.closest("button")).toBeDisabled();
  });

  it("shows pulsing indicator with status-lost styling when pending", () => {
    mockSessionOverride = { state: "active", has_pending_directive: true };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const indicator = screen.getByTestId("shutdown-pending-indicator");
    expect(indicator.className).toContain("animate-pulse");
    expect(indicator).toBeDisabled();
    expect(indicator.getAttribute("aria-label")).toBe("Shutdown in progress");
  });

  it("hides Stop Agent button for observer-only sessions (claude-code)", () => {
    // Claude Code hooks fire after the event; the plugin cannot
    // interrupt the agent. context.supports_directives=false must
    // hide the kill switch so operators aren't misled into clicking
    // a button that silently no-ops.
    mockSessionOverride = {
      state: "active",
      has_pending_directive: false,
      context: { supports_directives: false },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByText("Stop Agent")).not.toBeInTheDocument();
    expect(screen.queryByText("Shutdown pending")).not.toBeInTheDocument();
  });

  // A Claude Code session reported over OpenTelemetry: what ingestion
  // stores on the synthetic session_start (client_type claude_code,
  // context.telemetry=otlp, supports_directives=false, the exporter's
  // service.version as claude_code_version), under a custom flavor.
  const otlpSession = {
    state: "active",
    has_pending_directive: false,
    client_type: "claude_code",
    flavor: "test-agent",
    context: {
      telemetry: "otlp",
      supports_directives: false,
      claude_code_session_id: "cc-1",
      claude_code_version: "2.1.316",
    },
  };

  it("an OTLP session is observer class: no Stop Agent, no Directives tab", () => {
    mockSessionOverride = otlpSession;
    // A sensor registered a directive under the same flavor; the
    // OTLP session still offers no way to trigger it.
    mockCustomDirectives = [
      {
        id: "cd-otlp",
        fingerprint: "fp-otlp",
        name: "rotate-model",
        description: "",
        flavor: "test-agent",
        parameters: [],
        registered_at: "2026-04-07T10:00:00Z",
        last_seen_at: "2026-04-07T12:00:00Z",
      },
    ];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByTestId("session-drawer-stop-agent")).not.toBeInTheDocument();
    expect(screen.queryByText("Stop Agent")).not.toBeInTheDocument();
    expect(screen.queryByTestId("drawer-tab-directives")).not.toBeInTheDocument();
  });

  it("an OTLP session's header names Claude Code via OpenTelemetry and its version", () => {
    mockSessionOverride = otlpSession;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const badge = screen.getByTestId("claude-code-badge");
    expect(badge).toHaveTextContent("Claude Code");
    expect(badge).toHaveTextContent("v2.1.316");
    const source = screen.getByTestId("session-source-label");
    expect(source).toHaveTextContent("via OpenTelemetry");
    expect(source.getAttribute("data-telemetry")).toBe("otlp");
  });

  // A session an agent framework reported over OpenTelemetry GenAI, as
  // ingestion's assembler starts it (ARCHITECTURE.md > GenAI dialect).
  const genaiSession = {
    state: "closed",
    client_type: "otlp",
    framework: "pydantic_ai",
    flavor: "weather-app",
    agent_name: "weather-app/weather_agent",
    context: {
      telemetry: "otlp",
      supports_directives: false,
      frameworks: ["pydantic_ai/2.64.0"],
      otel_trace_id: "259e4dd18702beed2616b80e5f1daa4c",
      otel_span_id: "a6f808f769fddaca",
      otel_scope: "pydantic-ai",
      otel_assembly: "complete",
    },
  };

  it("an agent framework's OTLP session gets the OpenTelemetry header, not the Claude Code one", () => {
    mockSessionOverride = genaiSession;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByTestId("claude-code-badge")).toBeNull();
    const badge = screen.getByTestId("otel-session-badge");
    expect(screen.getByTestId("otel-session-framework")).toHaveTextContent("Pydantic AI");
    expect(badge).toHaveTextContent("v2.64.0");
    const source = screen.getByTestId("session-source-label");
    expect(source).toHaveTextContent("via OpenTelemetry");
    expect(source.getAttribute("data-telemetry")).toBe("otlp");
    // Its own tooltip, not the Claude Code exporter's.
    expect(source.getAttribute("title")).toBe(
      "Reported by Pydantic AI's OpenTelemetry instrumentation: observe only, no directives reach it",
    );
    const trace = screen.getByTestId("otel-session-trace-id");
    expect(trace).toHaveTextContent("trace 259e4dd1");
    expect(trace.getAttribute("title")).toBe("OpenTelemetry trace 259e4dd18702beed2616b80e5f1daa4c");
    expect(screen.queryByTestId("otel-session-unattributed")).toBeNull();
    expect(screen.queryByTestId("session-drawer-stop-agent")).toBeNull();
  });

  it("marks a trace's unattributed session and keeps the relationship pill in the header", () => {
    mockSessionOverride = {
      ...genaiSession,
      framework: "openai_agents",
      parent_session_id: "parent-1",
      context: {
        ...genaiSession.context,
        frameworks: ["openai_agents"],
        otel_unattributed: true,
      },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("otel-session-framework")).toHaveTextContent("OpenAI Agents");
    expect(screen.getByTestId("otel-session-unattributed")).toHaveTextContent("unattributed");
    const badge = screen.getByTestId("otel-session-badge");
    expect(badge).toContainElement(screen.getByTestId("drawer-headline-relationship-pill"));
    // The generic relationship row does not render a second pill.
    expect(screen.queryByTestId("session-headline-relationship")).toBeNull();
  });

  it("an event without content in a capture-on run says it recorded none rather than that capture is off", () => {
    mockSessionOverride = { ...genaiSession, capture_enabled: true };
    const directEvent = { ...baseEvents[1], id: "e-call", has_content: false };
    render(
      <SessionDrawer
        sessionId="s1"
        onClose={() => {}}
        directEventDetail={directEvent}
        onClearDirectEvent={() => {}}
      />,
    );
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    expect(screen.getByTestId("prompts-no-content-for-event")).toHaveTextContent(
      "No content was recorded for this event.",
    );
    expect(screen.getByTestId("prompts-no-content-reason")).toHaveTextContent(
      "A call that carries only its tool definitions stores none.",
    );
    expect(screen.queryByText(/Prompt capture is not enabled/)).toBeNull();
  });

  it("a compaction in a Claude Agent SDK run does not say that capture is off", () => {
    mockSessionOverride = { client_type: "claude_agent_sdk", capture_prompts: true, capture_enabled: true };
    // The run's own read names no client on its events.
    const directEvent = {
      ...baseEvents[1],
      id: "e-compacted",
      event_type: "session_signal",
      has_content: false,
      payload: { signal: "context_compacted", signal_data: { trigger: "manual" } },
    };
    render(
      <SessionDrawer
        sessionId="s1"
        onClose={() => {}}
        directEventDetail={directEvent}
        onClearDirectEvent={() => {}}
      />,
    );
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    expect(screen.getByTestId("signal-prompts-empty")).toHaveTextContent("This event carries no captured text.");
  });

  it("a capture-on run that stored no content says the run recorded none, and why", () => {
    // E5-style: the framework's own content switch was off, so no
    // event has content (capture_enabled false) though the run's
    // stored posture is on.
    mockSessionOverride = { ...genaiSession, capture_prompts: true, capture_enabled: false };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    expect(screen.getByTestId("prompts-no-content-for-run")).toHaveTextContent(
      "No content was recorded for this run.",
    );
    expect(screen.getByTestId("prompts-no-content-reason")).toHaveTextContent(
      "the framework sent no content for any call",
    );
    expect(screen.queryByText(/Prompt capture is not enabled/)).toBeNull();
  });

  it("a capture-off run that stored no content keeps the disabled state", () => {
    mockSessionOverride = { ...genaiSession, capture_prompts: false, capture_enabled: false };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    expect(screen.getByTestId("prompts-capture-disabled")).toHaveTextContent(
      "Prompt capture is not enabled for this deployment.",
    );
    expect(screen.queryByTestId("prompts-no-content-for-run")).toBeNull();
  });

  it("a capture-on sensor run with no content says so without a framework reason", () => {
    mockSessionOverride = { capture_prompts: true, capture_enabled: false };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    expect(screen.getByTestId("prompts-no-content-for-run")).toHaveTextContent(
      "No content was recorded for this run.",
    );
    expect(screen.queryByTestId("prompts-no-content-reason")).toBeNull();
  });

  it("an event of a capture-on run with no content anywhere says the event recorded none", () => {
    mockSessionOverride = { ...genaiSession, capture_prompts: true, capture_enabled: false };
    const directEvent = { ...baseEvents[1], id: "e-call", has_content: false };
    render(
      <SessionDrawer
        sessionId="s1"
        onClose={() => {}}
        directEventDetail={directEvent}
        onClearDirectEvent={() => {}}
      />,
    );
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    expect(screen.getByTestId("prompts-no-content-for-event")).toHaveTextContent(
      "No content was recorded for this event.",
    );
  });

  it("an ended run's duration is start to end, not its age", () => {
    mockSessionOverride = {
      ...genaiSession,
      started_at: "2026-04-07T10:00:00Z",
      ended_at: "2026-04-07T10:00:42Z",
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("metadata-duration")).toHaveTextContent("42s");
  });

  it("an open run's duration waits for the read of a reopened run", () => {
    mockSessionOverride = { started_at: "2026-04-07T10:00:00Z", ended_at: null };
    mockOutdated = true;
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("metadata-duration")).toHaveTextContent(/^—$/);

    mockOutdated = false;
    mockSessionOverride = {
      started_at: "2026-04-07T10:00:00Z",
      ended_at: "2026-04-07T10:00:42Z",
    };
    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("metadata-duration")).toHaveTextContent("42s");
  });

  it("an event without content in a capture-off run keeps the disabled state", () => {
    mockSessionOverride = { ...genaiSession, capture_prompts: false, capture_enabled: false };
    const directEvent = { ...baseEvents[1], id: "e-call", has_content: false };
    render(
      <SessionDrawer
        sessionId="s1"
        onClose={() => {}}
        directEventDetail={directEvent}
        onClearDirectEvent={() => {}}
      />,
    );
    fireEvent.click(screen.getByTestId("detail-tab-prompts"));
    expect(screen.getByTestId("prompts-capture-disabled")).toHaveTextContent(
      "Prompt capture is not enabled for this deployment.",
    );
  });

  it("a plugin session's header names Claude Code via plugin", () => {
    mockSessionOverride = {
      client_type: "claude_code",
      flavor: "claude-code",
      context: { supports_directives: false, frameworks: ["claude-code/2.1.0"] },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const source = screen.getByTestId("session-source-label");
    expect(source).toHaveTextContent("via plugin");
    expect(source.getAttribute("data-telemetry")).toBe("plugin");
  });

  it("shows enabled Stop Agent button for active session", () => {
    mockSessionOverride = { state: "active", has_pending_directive: false };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const btn = screen.getByText("Stop Agent");
    expect(btn).toBeInTheDocument();
    expect(btn.closest("button")).not.toBeDisabled();
  });

  it("shows no state and no Stop Agent for a run read before it was opened, until it is read again", () => {
    mockOutdated = true;
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByTestId("session-drawer-state")).toBeNull();
    expect(screen.queryByTestId("session-drawer-stop-agent")).toBeNull();
    expect(screen.getByTestId("session-event-feed")).toBeInTheDocument();

    mockOutdated = false;
    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("session-drawer-state")).toHaveAttribute("data-state", "active");
    expect(screen.getByTestId("session-drawer-stop-agent")).toBeInTheDocument();
  });

  // The badge sits on the drawer's own surface.
  const DRAWER_SURFACE = { name: "--surface", layers: ["var(--surface)"] };

  it.each(["active", "idle", "stale", "closed", "lost", "a state this build does not know"])(
    "the state badge's label reads over its tint in both themes: %s",
    (state) => {
      mockSessionOverride = { state };
      render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      const { color, background } = screen.getByTestId("session-drawer-state").style;
      const tokens = readThemeTokens();
      for (const theme of THEMES) {
        expect(labelRatio(tokens[theme], color, background, DRAWER_SURFACE), theme).toBeGreaterThanOrEqual(
          TEXT_SAFE_FLOOR,
        );
      }
    },
  );

  it("says in the state badge that a closed run was interrupted", () => {
    mockSessionOverride = { state: "closed", client_type: "claude_code" };
    const end = { ...baseEvents[0]!, id: "e9", event_type: "session_end", occurred_at: "2026-04-07T10:05:00Z" };
    mockEventsOverride = [
      ...baseEvents,
      { ...end, payload: { end_reason: "interrupted" } },
    ] as unknown as typeof baseEvents;
    const { unmount } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("session-drawer-state")).toHaveTextContent("closed · interrupted");
    expect(screen.getByTestId("session-drawer-state")).toHaveAttribute("data-state", "closed");
    unmount();

    mockEventsOverride = [...baseEvents, end] as unknown as typeof baseEvents;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("session-drawer-state")).toHaveTextContent(/^closed$/);
  });

  it("opens confirmation dialog on Stop Agent click", () => {
    mockSessionOverride = { state: "active", has_pending_directive: false };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Stop Agent"));
    expect(screen.getByText("Stop this agent?")).toBeInTheDocument();
  });

  it("calls createDirective on confirm", async () => {
    mockSessionOverride = { state: "active", has_pending_directive: false };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Stop Agent"));
    const buttons = screen.getAllByText("Stop Agent");
    const confirmBtn = buttons[buttons.length - 1];
    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(createDirective).toHaveBeenCalledWith({
        action: "shutdown",
        session_id: "s1-abcdef-1234",
        reason: "manual_kill_switch",
        grace_period_ms: 5000,
      });
    });
  });

  it("renders Timeline and Prompts tabs", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByText("Timeline")).toBeInTheDocument();
    expect(screen.getByText("Prompts")).toBeInTheDocument();
  });

  it("defaults to Timeline tab showing event feed", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByText("START")).toBeInTheDocument();
    expect(screen.getByText("LLM CALL")).toBeInTheDocument();
  });

  it("shows disabled message on Prompts tab when no events have content", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    expect(
      screen.getByText("Prompt capture is not enabled for this deployment.")
    ).toBeInTheDocument();
  });

  it("shows event list on Prompts tab when events have content", () => {
    mockEventsOverride = eventsWithContent;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    // The content event should show as a clickable badge row
    const badges = screen.getAllByText("LLM CALL");
    expect(badges.length).toBeGreaterThanOrEqual(1);
  });

  it("lists an MCP tool call and prompt fetch that stored content, and opens one", async () => {
    const row = (id: string, eventType: string, toolName: string | null, hasContent: boolean, at: string) => ({
      id, session_id: "s1", flavor: "test", event_type: eventType as "post_call", model: null,
      tokens_input: null, tokens_output: null, tokens_total: null, latency_ms: null,
      tool_name: toolName, has_content: hasContent, occurred_at: at,
    });
    mockEventsOverride = [
      row("m1", "mcp_tool_call", "read_file", true, "2026-04-07T10:01:00Z"),
      row("m2", "mcp_prompt_get", "greet", true, "2026-04-07T10:02:00Z"),
      // Without stored content an MCP call has nothing to open.
      row("m3", "mcp_tool_call", "list_dir", false, "2026-04-07T10:03:00Z"),
      // Discovery and resource reads are not listed.
      row("m4", "mcp_tool_list", null, true, "2026-04-07T10:04:00Z"),
      row("m5", "mcp_resource_read", null, true, "2026-04-07T10:05:00Z"),
    ];
    mockFetchEventContent.mockResolvedValueOnce({
      event_id: "m1", session_id: "s1", provider: "mcp", model: "filesystem",
      system_prompt: null, messages: [], tools: null, response: {},
      tool_input: { path: "/etc/hosts" }, captured_at: "2026-04-07T10:01:00Z",
    });
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    expect(screen.getByTestId("prompts-row-m1")).toHaveTextContent("read_file");
    expect(screen.getByTestId("prompts-row-m2")).toHaveTextContent("greet");
    for (const id of ["m3", "m4", "m5"]) {
      expect(screen.queryByTestId(`prompts-row-${id}`)).not.toBeInTheDocument();
    }
    fireEvent.click(screen.getByTestId("prompts-row-m1"));
    await waitFor(() => expect(mockFetchEventContent).toHaveBeenCalledWith("m1"));
    expect(await screen.findByTestId("prompt-box-tool-input")).toHaveTextContent("/etc/hosts");
  });

  it("sorts Prompts tab rows newest-first to match Timeline", () => {
    // Regression guard for the mismatch reported on e4a0b990:
    // Timeline rendered descending but PromptsTab rendered ascending
    // because it received the un-reversed drawerEvents. Both tabs
    // should now consume the same displayEvents (reversed) array.
    mockEventsOverride = [
      { id: "p1", session_id: "s1", flavor: "test", event_type: "post_call" as const, model: "m", tokens_input: 1, tokens_output: 1, tokens_total: 2, latency_ms: 1, tool_name: null, has_content: true, occurred_at: "2026-04-07T10:00:00Z" },
      { id: "p2", session_id: "s1", flavor: "test", event_type: "post_call" as const, model: "m", tokens_input: 1, tokens_output: 1, tokens_total: 2, latency_ms: 1, tool_name: null, has_content: true, occurred_at: "2026-04-07T10:01:00Z" },
      { id: "p3", session_id: "s1", flavor: "test", event_type: "post_call" as const, model: "m", tokens_input: 1, tokens_output: 1, tokens_total: 2, latency_ms: 1, tool_name: null, has_content: true, occurred_at: "2026-04-07T10:02:00Z" },
    ];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    // rowRefs are registered by id; the rendered button elements
    // carry data-testid="prompts-row-<id>". Asking the DOM for all
    // three returns them in document order, which is render order.
    const rows = [
      screen.getByTestId("prompts-row-p1"),
      screen.getByTestId("prompts-row-p2"),
      screen.getByTestId("prompts-row-p3"),
    ];
    const positions = rows.map((r) =>
      Array.from(r.parentElement!.children).indexOf(r),
    );
    // Newest first: p3 (10:02) should come before p2 (10:01) before p1 (10:00).
    expect(positions[2]).toBeLessThan(positions[1]);
    expect(positions[1]).toBeLessThan(positions[0]);
  });

  it("switches back to Timeline tab", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    fireEvent.click(screen.getByText("Timeline"));
    expect(screen.getByText("START")).toBeInTheDocument();
  });

  it("opens on the initialTab when supplied (e.g. 'prompts')", () => {
    mockEventsOverride = eventsWithContent;
    const { container } = render(
      <SessionDrawer sessionId="s1" onClose={() => {}} initialTab="prompts" />
    );
    // Active tab gets a 2px accent border-bottom; the timeline tab
    // should NOT have it because Prompts is the active tab now.
    const promptsTab = screen.getByTestId("drawer-tab-prompts") as HTMLElement;
    expect(promptsTab.style.borderBottom).toMatch(/var\(--accent\)/);
    // Event feed (Timeline tab content) should be absent — the
    // START row would only render under the Timeline tab.
    expect(container.querySelector('[data-testid="event-row"]')).not.toBeInTheDocument();
  });

  it("re-applies initialTab when initialTab prop changes for the same session", () => {
    mockEventsOverride = eventsWithContent;
    const { rerender } = render(
      <SessionDrawer sessionId="s1" onClose={() => {}} />
    );
    // Defaults to Timeline.
    expect(
      (screen.getByTestId("drawer-tab-timeline") as HTMLElement).style.borderBottom,
    ).toMatch(/var\(--accent\)/);
    // Caller now requests Prompts (e.g. user clicked the camera icon).
    rerender(
      <SessionDrawer sessionId="s1" onClose={() => {}} initialTab="prompts" />
    );
    expect(
      (screen.getByTestId("drawer-tab-prompts") as HTMLElement).style.borderBottom,
    ).toMatch(/var\(--accent\)/);
  });

  it("has 520px width", () => {
    const { container } = render(
      <SessionDrawer sessionId="s1" onClose={() => {}} />
    );
    const drawer = container.querySelector("[class*='w-\\[520px\\]']");
    expect(drawer).toBeInTheDocument();
  });

  it("opens Mode 2 when directEventDetail is set", () => {
    const directEvent = baseEvents[1]; // post_call
    render(<SessionDrawer sessionId="s1" onClose={() => {}} directEventDetail={directEvent} onClearDirectEvent={() => {}} />);
    // Should show back nav bar immediately (Mode 2)
    expect(screen.getByTestId("back-to-session")).toBeInTheDocument();
  });

  it("open full detail switches to detail view", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    // Reversed: row[0]=post_call (LLM CALL)
    const rows = screen.getAllByTestId("event-row");
    fireEvent.click(rows[0]);
    // Click "Open full detail →"
    const detailLink = screen.getByTestId("open-full-detail");
    fireEvent.click(detailLink);
    // Should show back navigation
    expect(screen.getByTestId("back-to-session")).toBeInTheDocument();
    expect(screen.getByText("← Back to run")).toBeInTheDocument();
  });

  it("back navigation returns to session event list", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const rows = screen.getAllByTestId("event-row");
    fireEvent.click(rows[0]);
    fireEvent.click(screen.getByTestId("open-full-detail"));
    // Now click back
    fireEvent.click(screen.getByTestId("back-to-session"));
    // Should be back to session view with event rows
    expect(screen.getAllByTestId("event-row").length).toBeGreaterThanOrEqual(1);
  });

  it("back from Mode 2 returns to event list", () => {
    const directEvent = baseEvents[1];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} directEventDetail={directEvent} onClearDirectEvent={() => {}} />);
    fireEvent.click(screen.getByTestId("back-to-session"));
    expect(screen.getAllByTestId("event-row").length).toBeGreaterThanOrEqual(1);
  });

  // RUNTIME panel
  it("renders RUNTIME panel when session.context is non-empty", () => {
    mockSessionOverride = {
      context: {
        hostname: "agent-pod-7",
        os: "Linux",
        orchestration: "kubernetes",
        k8s_namespace: "agents",
        k8s_node: "node-1",
      },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("runtime-panel")).toBeInTheDocument();
    // Toggle to expand
    fireEvent.click(screen.getByTestId("runtime-panel-toggle"));
    expect(screen.getByTestId("runtime-key-hostname")).toBeInTheDocument();
    expect(screen.getByTestId("runtime-value-hostname")).toHaveTextContent(
      "agent-pod-7",
    );
    // kubernetes combined: '{namespace} / {node}'
    expect(screen.getByTestId("runtime-value-kubernetes")).toHaveTextContent(
      "agents / node-1",
    );
  });

  it("hides RUNTIME panel when session.context is missing or empty", () => {
    mockSessionOverride = { context: {} };
    const { rerender } = render(
      <SessionDrawer sessionId="s1" onClose={() => {}} />,
    );
    expect(screen.queryByTestId("runtime-panel")).not.toBeInTheDocument();

    mockSessionOverride = {}; // no context field at all
    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByTestId("runtime-panel")).not.toBeInTheDocument();
  });

  it("RUNTIME panel excludes mcp_servers (rendered by its own dedicated panel)", () => {
    // Regression guard: ``mcp_servers`` is an array of objects
    // — falling through to the alphabetical-leftover loop's
    // ``String(value)`` rendered it as ``[object Object]`` on
    // every session that carried MCP servers. ``buildRuntimeRows``
    // explicitly excludes ``mcp_servers`` so the dedicated
    // MCP SERVERS collapsible panel below is the sole renderer.
    mockSessionOverride = {
      context: {
        hostname: "test-host",
        mcp_servers: [
          { name: "ChunkHound", capabilities: {} },
          { name: "BigQuery", capabilities: {} },
        ],
      },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("runtime-panel-toggle"));
    // hostname renders normally...
    expect(screen.getByTestId("runtime-value-hostname")).toHaveTextContent(
      "test-host",
    );
    // ...but mcp_servers must NOT appear in the RUNTIME panel.
    expect(screen.queryByTestId("runtime-key-mcp_servers")).not.toBeInTheDocument();
    expect(screen.queryByTestId("runtime-value-mcp_servers")).not.toBeInTheDocument();
    // Final guard: assert no ``[object Object]`` substring leaks
    // anywhere inside the RUNTIME panel. The testid-absence checks
    // above close the named-field path; this catches any future
    // array-of-objects field that escapes the exclusion list and
    // gets ``String()``-coerced through the alphabetical-leftover
    // loop. Scoped to the runtime panel so the MCP SERVERS panel's
    // own rendering of the same array doesn't false-positive.
    const runtimePanel = screen.getByTestId("runtime-panel");
    expect(runtimePanel.textContent ?? "").not.toContain("[object Object]");
  });

  // Ingestion takes any JSON as the context's values. String() of the first
  // of these throws; React refuses an object as text.
  it.each(['{"toString":"x","valueOf":"y"}', '[{"toString":"x"}]', '{"a":1}', '["a",null]', "7", "true", '""', "null"])(
    "opens the run and its context panels when the context's values are %s",
    (json) => {
      const v: unknown = JSON.parse(json);
      const server = { name: v, transport: v, version: v, protocol_version: v, instructions: v, server_url: v };
      const contexts: Record<string, unknown>[] = [
        { custom: v, hostname: v, os: v, arch: v, orchestration: v, git_commit: v, k8s_node: v, compose_service: v },
        { hostname: "h", frameworks: v, mcp_servers: v },
        { hostname: "h", frameworks: ["f/1.0", v], mcp_servers: [v, server, { ...server, capabilities: v }] },
      ];
      for (const context of contexts) {
        mockSessionOverride = { context };
        const { unmount } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
        for (const panel of ["runtime-panel", "mcp-servers-panel"]) {
          const toggle = screen.queryByTestId(`${panel}-toggle`);
          if (toggle) fireEvent.click(toggle);
        }
        expect(screen.getByTestId("session-metadata-bar")).toBeInTheDocument();
        unmount();
      }
    },
  );

  it("decides about an MCP server by its address and does not show it, as an older one holds a credential", async () => {
    const resolve = vi.mocked(resolveMCPPolicy);
    resolve.mockImplementation(({ server_url }) =>
      Promise.resolve({
        decision: "block",
        decision_path: "global_entry",
        policy_id: "p",
        scope: "global",
        fingerprint: "f",
        server_url,
      }),
    );
    // As version 0.12.2 recorded it: the sensor as server_url, the Claude Code
    // plugin as endpoint.
    const address = (client: string) =>
      `stdio://npx mcp-remote https://${client}.example/mcp --header Authorization: Bearer planted-SECRET`;
    mockSessionOverride = {
      context: {
        mcp_servers: [
          { name: "sensor", transport: "stdio", server_url: address("sensor") },
          { name: "plugin", transport: "stdio", endpoint: address("plugin") },
          { name: "none", transport: null, endpoint: null },
        ],
      },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("mcp-servers-panel-toggle"));
    for (const name of ["sensor", "plugin"]) {
      await waitFor(() => expect(screen.getByTestId(`mcp-server-row-${name}`)).toHaveTextContent("BLOCK"));
    }
    expect(resolve.mock.calls.map(([params]) => params.server_url).sort()).toEqual([
      address("plugin"),
      address("sensor"),
    ]);
    expect(screen.getByTestId("mcp-server-row-none")).toHaveTextContent("no URL");
    expect(document.body.innerHTML).not.toMatch(/planted-SECRET|sensor\.example|plugin\.example/);
  });

  it("shows a context value that has no text of its own as its JSON", () => {
    mockSessionOverride = { context: { evil: JSON.parse('{"toString":"x","valueOf":"y"}') } };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("runtime-panel-toggle"));
    expect(screen.getByTestId("runtime-value-evil")).toHaveTextContent('{"toString":"x","valueOf":"y"}');
  });

  it("RUNTIME panel combines git fields into a single row", () => {
    mockSessionOverride = {
      context: {
        git_commit: "abc1234",
        git_branch: "main",
        git_repo: "flightdeck",
      },
    };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("runtime-panel-toggle"));
    // git: '{commit} · {branch} · {repo}'
    expect(screen.getByTestId("runtime-value-git")).toHaveTextContent(
      "abc1234 · main · flightdeck",
    );
    // The individual git_* keys must NOT be rendered separately --
    // they were consumed by the combined row.
    expect(screen.queryByTestId("runtime-key-git_commit")).not.toBeInTheDocument();
    expect(screen.queryByTestId("runtime-key-git_branch")).not.toBeInTheDocument();
    expect(screen.queryByTestId("runtime-key-git_repo")).not.toBeInTheDocument();
  });

  it("events shown newest first", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const badges = screen.getAllByTestId("event-type-pill");
    // baseEvents: e1=session_start (10:00), e2=post_call (10:01)
    // Reversed: first badge should be LLM CALL (newest), last should be START (oldest)
    expect(badges[0].textContent).toBe("LLM CALL");
    expect(badges[badges.length - 1].textContent).toBe("START");
  });

  // ---- ATTACH badge ----

  it("session_start matching the attachments array renders an ATTACH badge and original keeps START", () => {
    // e1 is the original session_start at 10:00:00. Add a second
    // session_start (e_attach) at 10:02:00 that matches an entry in
    // the attachments array within the ±2s window. The drawer must
    // render ATTACH for the second and keep START for the first.
    mockEventsOverride = [
      baseEvents[0],
      baseEvents[1],
      {
        id: "e-attach",
        session_id: "s1",
        flavor: "test",
        event_type: "session_start" as const,
        model: null,
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        latency_ms: null,
        tool_name: null,
        has_content: false,
        occurred_at: "2026-04-07T10:02:00Z",
      },
    ];
    mockAttachments = ["2026-04-07T10:02:01Z"];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);

    // Expect at least one ATTACH badge and at least one START badge.
    const attachBadges = screen.getAllByTestId("event-type-pill")
      .filter((el) => el.textContent === "ATTACH");
    const startBadges = screen.getAllByTestId("event-type-pill")
      .filter((el) => el.textContent === "START");
    expect(attachBadges.length).toBe(1);
    expect(startBadges.length).toBe(1);

    // The ATTACH badge must use the amber warning colour on both
    // background and text, matching the pill shape of START/END.
    // --warning is the actual amber token in themes.css; the earlier
    // --status-warn pointed at nothing, so color-mix resolved to
    // transparent and the pill looked like plain text.
    const styleAttr = attachBadges[0].getAttribute("style") ?? "";
    expect(styleAttr).toContain("var(--warning)");
    expect(styleAttr).toContain("color-mix(in srgb, var(--warning) 15%");
  });

  it("ATTACH badge surfaces the attachment tooltip on hover via Radix Tooltip", async () => {
    // Radix Tooltip renders its content in a portal only while the
    // trigger has pointer focus, so we drive a real hover + poll for
    // the content to appear. getByRole('tooltip') is the reliable
    // handle -- Radix adds role="tooltip" to the content element.
    mockEventsOverride = [
      {
        id: "e-attach",
        session_id: "s1",
        flavor: "test",
        event_type: "session_start" as const,
        model: null,
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        latency_ms: null,
        tool_name: null,
        has_content: false,
        occurred_at: "2026-04-07T10:02:00Z",
      },
    ];
    mockAttachments = ["2026-04-07T10:02:01Z"];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);

    const badge = screen.getAllByTestId("event-type-pill")
      .find((el) => el.textContent === "ATTACH");
    expect(badge).toBeDefined();
    fireEvent.pointerEnter(badge!);
    fireEvent.focus(badge!);
    // Radix renders the tooltip content in both the visible portal
    // and a hidden aria-describedby clone, so multiple matches is
    // the expected healthy state. getAllByText avoids the single-
    // match restriction of getByText.
    await waitFor(() => {
      expect(
        screen.getAllByText("Agent re-attached with the same session ID")
          .length,
      ).toBeGreaterThan(0);
    });
  });

  it("a re-attaching start dated well before its attachment still shows ATTACH (OpenTelemetry late records)", () => {
    // The OTLP assembler dates its re-attaching start one microsecond
    // before the late records it wraps (10:02:00), while ingestion
    // stamps the attachment when the records arrive, minutes later
    // (10:09:30). The original start, at started_at, keeps START.
    mockEventsOverride = [
      baseEvents[0],
      baseEvents[1],
      {
        id: "e-otlp-attach",
        session_id: "s1",
        flavor: "test",
        event_type: "session_start" as const,
        model: null,
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        latency_ms: null,
        tool_name: null,
        has_content: false,
        occurred_at: "2026-04-07T10:02:00.000000Z",
      },
    ];
    mockAttachments = ["2026-04-07T10:09:30Z"];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const pills = screen.getAllByTestId("event-type-pill");
    expect(pills.filter((el) => el.textContent === "ATTACH")).toHaveLength(1);
    expect(pills.filter((el) => el.textContent === "START")).toHaveLength(1);
  });

  it("session_start without matching attachment keeps the START badge", () => {
    // Attachments array is empty: every session_start is the
    // original. The only session_start in baseEvents must render as
    // START, never ATTACH.
    mockAttachments = [];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const badges = screen.getAllByTestId("event-type-pill");
    expect(badges.some((b) => b.textContent === "ATTACH")).toBe(false);
    expect(badges.some((b) => b.textContent === "START")).toBe(true);
  });

  // ---- Directives tab ----

  const fakeDirective: CustomDirective = {
    id: "cd-1",
    fingerprint: "fp-abc",
    name: "rotate-model",
    description: "Rotate the active model",
    flavor: "test-agent",
    parameters: [],
    registered_at: "2026-04-07T10:00:00Z",
    last_seen_at: "2026-04-07T12:00:00Z",
  };

  it("Directives tab is shown when the session's flavor has a registered directive", () => {
    mockCustomDirectives = [fakeDirective];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("drawer-tab-directives")).toBeInTheDocument();
  });

  it("Directives tab is hidden for a client that runs no custom handlers, while Stop stays", () => {
    // An enforcement-on Claude Code plugin session takes Stop but
    // answers a custom directive with an error; so does an Agent SDK
    // run. Directives registered under the flavor are not offered.
    mockCustomDirectives = [fakeDirective];
    for (const override of [
      { client_type: "claude_code", context: { supports_directives: true } },
      { client_type: "claude_agent_sdk" },
    ]) {
      mockSessionOverride = { state: "active", ...override };
      const { unmount } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      expect(screen.queryByTestId("drawer-tab-directives")).not.toBeInTheDocument();
      expect(screen.getByTestId("session-drawer-stop-agent")).toBeInTheDocument();
      unmount();
    }
  });

  it("Directives tab is shown for a sensor session whose flavor has a directive", () => {
    mockCustomDirectives = [fakeDirective];
    mockSessionOverride = { client_type: "flightdeck_sensor" };
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("drawer-tab-directives")).toBeInTheDocument();
  });

  it("Directives tab is hidden when the flavor has no registered directives", () => {
    mockCustomDirectives = []; // explicit reset
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(
      screen.queryByTestId("drawer-tab-directives"),
    ).not.toBeInTheDocument();
  });

  it("Directives tab is hidden when directives exist but for a DIFFERENT flavor", () => {
    mockCustomDirectives = [{ ...fakeDirective, flavor: "other-agent" }];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(
      screen.queryByTestId("drawer-tab-directives"),
    ).not.toBeInTheDocument();
  });

  it("Trigger button on Directives tab calls triggerCustomDirective with the session id", async () => {
    mockCustomDirectives = [fakeDirective];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("drawer-tab-directives"));
    fireEvent.click(screen.getByTestId("directive-run-rotate-model"));
    await waitFor(() => {
      expect(mockTriggerCustomDirective).toHaveBeenCalledTimes(1);
    });
    const call = mockTriggerCustomDirective.mock.calls[0][0];
    expect(call.directive_name).toBe("rotate-model");
    expect(call.fingerprint).toBe("fp-abc");
    // SessionDrawer always passes the session id; flavor must be
    // omitted so the worker fans the directive to ONLY this session.
    expect(call.session_id).toBe("s1-abcdef-1234");
    expect(call.flavor).toBeUndefined();
  });
});

// -----------------------------------------------------------------------
// Headline relationship pill (parent/child topology badge next to the
// CODING AGENT pill / above the metadata grid for non-Claude sessions).
// -----------------------------------------------------------------------
import { fetchSessions, fetchSession } from "@/lib/api";
const mockFetchSessions = fetchSessions as ReturnType<typeof vi.fn>;
const mockFetchSession = fetchSession as ReturnType<typeof vi.fn>;

describe("SessionDrawer — headline relationship pill", () => {
  it("renders ↳ <parent> for a child session", async () => {
    mockSessionOverride = { parent_session_id: "p-1" };
    mockFetchSessions.mockResolvedValue({
      sessions: [],
      total: 0,
      limit: 1,
      offset: 0,
      has_more: false,
    });
    mockFetchSession.mockResolvedValue({
      session: {
        ...baseSession,
        session_id: "p-1",
        agent_name: "alice@Build-01",
      },
      events: [],
    });
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const pill = await screen.findByTestId("drawer-headline-relationship-pill");
    expect(pill.getAttribute("data-mode")).toBe("child");
    expect(pill.textContent).toContain("alice@Build-01");
  });

  it("renders → N for a parent session with children", async () => {
    mockSessionOverride = { parent_session_id: null };
    mockFetchSessions.mockResolvedValue({
      sessions: [{ session_id: "c-1" }],
      total: 4,
      limit: 1,
      offset: 0,
      has_more: true,
    });
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const pill = await screen.findByTestId("drawer-headline-relationship-pill");
    expect(pill.getAttribute("data-mode")).toBe("parent");
    expect(pill.textContent).toContain("4");
  });

  it("renders nothing for a lone session (no parent, no children)", async () => {
    mockSessionOverride = { parent_session_id: null };
    mockFetchSessions.mockResolvedValue({
      sessions: [],
      total: 0,
      limit: 1,
      offset: 0,
      has_more: false,
    });
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    // The probe fetch is async — waitFor lets the effect resolve so a
    // stale-render false negative doesn't pass this test.
    await waitFor(() => {
      expect(mockFetchSessions).toHaveBeenCalled();
    });
    expect(
      screen.queryByTestId("drawer-headline-relationship-pill"),
    ).toBeNull();
  });

  it("clicking the child pill invokes onSwitchSession with the parent id", async () => {
    mockSessionOverride = { parent_session_id: "p-1" };
    mockFetchSessions.mockResolvedValue({
      sessions: [],
      total: 0,
      limit: 1,
      offset: 0,
      has_more: false,
    });
    mockFetchSession.mockResolvedValue({
      session: {
        ...baseSession,
        session_id: "p-1",
        agent_name: "alice@Build-01",
      },
      events: [],
    });
    const onSwitchSession = vi.fn();
    render(
      <SessionDrawer
        sessionId="s1"
        onClose={() => {}}
        onSwitchSession={onSwitchSession}
      />,
    );
    const pill = await screen.findByTestId("drawer-headline-relationship-pill");
    fireEvent.click(pill);
    expect(onSwitchSession).toHaveBeenCalledWith("p-1");
  });
});

// -----------------------------------------------------------------------
// Drawer events pagination
// -----------------------------------------------------------------------

import { fetchOlderEvents } from "@/lib/api";
import { invalidateSessionCache } from "@/hooks/useSession";

const mockFetchOlderEvents = fetchOlderEvents as ReturnType<typeof vi.fn>;
const mockInvalidateSessionCache = invalidateSessionCache as ReturnType<typeof vi.fn>;

describe("SessionDrawer — each tab keeps its own scroll position, and Back returns to the opened row", () => {
  // jsdom has no layout: scrollTop is 0 and assigning it does nothing.
  // Here it holds what is assigned, as a browser's does within range.
  const scrollTops = new WeakMap<Element, number>();
  beforeEach(() => {
    Object.defineProperty(HTMLElement.prototype, "scrollTop", {
      configurable: true,
      get(this: HTMLElement) {
        return scrollTops.get(this) ?? 0;
      },
      set(this: HTMLElement, value: number) {
        scrollTops.set(this, value);
      },
    });
    Element.prototype.scrollIntoView = vi.fn();
  });
  afterEach(() => {
    delete (HTMLElement.prototype as { scrollTop?: number }).scrollTop;
  });

  /** The user scrolls the tab content to ``top``. */
  function scrollTo(container: HTMLElement, top: number) {
    container.scrollTop = top;
    fireEvent.scroll(container);
  }

  const content = () => screen.getByTestId("session-drawer-tab-content");

  it("names each view of the tab content apart: a tab, the Prompts list, each call opened from it", () => {
    expect(tabContentView("timeline", null)).toBe("timeline");
    expect(tabContentView("timeline", "e3")).toBe("timeline");
    expect(tabContentView("prompts", null)).toBe("prompts-list");
    expect(tabContentView("prompts", "e3")).toBe("prompts-call:e3");
    expect(tabContentView("prompts", "e4")).not.toBe(tabContentView("prompts", "e3"));
  });

  it("the Prompts tab opens at its own top after the Timeline was scrolled, and each tab comes back where it was left", () => {
    mockEventsOverride = eventsWithContent;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    scrollTo(content(), 600);

    fireEvent.click(screen.getByText("Prompts"));
    expect(content().scrollTop).toBe(0);
    scrollTo(content(), 250);

    fireEvent.click(screen.getByText("Timeline"));
    expect(content().scrollTop).toBe(600);

    fireEvent.click(screen.getByText("Prompts"));
    expect(content().scrollTop).toBe(250);
  });

  it("Back from a call opened from the list returns the list where it was, focus on that call's row", () => {
    mockEventsOverride = eventsWithContent;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    scrollTo(content(), 400);

    fireEvent.click(screen.getByTestId("prompts-row-e3"));
    expect(screen.getByText("← Back to event list")).toBeInTheDocument();
    // The call opens at its top, not at the list's offset.
    expect(content().scrollTop).toBe(0);

    fireEvent.click(screen.getByText("← Back to event list"));
    expect(content().scrollTop).toBe(400);
    expect(document.activeElement).toBe(screen.getByTestId("prompts-row-e3"));
  });

  it("Back after the Timeline's View Prompts → focuses the row it highlights", () => {
    mockEventsOverride = eventsWithContent;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getAllByTestId("event-row")[0]!);
    fireEvent.click(screen.getByText("View Prompts →"));
    expect(content().scrollTop).toBe(0);

    fireEvent.click(screen.getByText("← Back to event list"));
    const row = screen.getByTestId("prompts-row-e3");
    expect(row.getAttribute("data-focused")).toBe("true");
    expect(document.activeElement).toBe(row);
  });

  it("a call left open keeps its own position across a tab switch; a call opened again starts at its top", () => {
    mockEventsOverride = eventsWithContent;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    fireEvent.click(screen.getByTestId("prompts-row-e3"));
    scrollTo(content(), 180);

    fireEvent.click(screen.getByText("Timeline"));
    fireEvent.click(screen.getByText("Prompts"));
    expect(screen.getByText("← Back to event list")).toBeInTheDocument();
    expect(content().scrollTop).toBe(180);

    fireEvent.click(screen.getByText("← Back to event list"));
    fireEvent.click(screen.getByTestId("prompts-row-e3"));
    expect(content().scrollTop).toBe(0);
  });

  it("another run starts with no positions of its own", () => {
    mockEventsOverride = eventsWithContent;
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    scrollTo(content(), 320);
    fireEvent.click(screen.getByText("Timeline"));
    scrollTo(content(), 500);

    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    // The first run's drawer may still be animating out beside it.
    const drawer = document.querySelector<HTMLElement>('[data-session-id="s2"]')!;
    const next = () => within(drawer).getByTestId("session-drawer-tab-content");
    expect(next().scrollTop).toBe(0);
    fireEvent.click(within(drawer).getByText("Prompts"));
    expect(next().scrollTop).toBe(0);
  });

  it("a run returned to while its panel slides out starts at its top and keeps its positions and focus again", () => {
    mockEventsOverride = eventsWithContent;
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const panel = document.querySelector<HTMLElement>('[data-session-id="s1"]')!;
    const own = within(panel);
    const ownContent = () => own.getByTestId("session-drawer-tab-content");
    scrollTo(ownContent(), 500);

    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    // The same panel, not a new one.
    expect(document.querySelector('[data-session-id="s1"]')).toBe(panel);
    expect(ownContent().scrollTop).toBe(0);

    scrollTo(ownContent(), 300);
    fireEvent.click(own.getByText("Prompts"));
    expect(ownContent().scrollTop).toBe(0);
    fireEvent.click(own.getByTestId("prompts-row-e3"));
    expect(own.getByText("← Back to event list")).toHaveFocus();
    fireEvent.click(own.getByText("← Back to event list"));
    expect(own.getByTestId("prompts-row-e3")).toHaveFocus();
    fireEvent.click(own.getByText("Timeline"));
    expect(ownContent().scrollTop).toBe(300);
  });

  it("a plain return to the Prompts tab after a View Prompts → round trip keeps the list where it was left", () => {
    // The highlighted row is brought into view when the user arrives for
    // it (Back from the call), not every time the tab is shown again.
    mockEventsOverride = eventsWithContent;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getAllByTestId("event-row")[0]!);
    fireEvent.click(screen.getByText("View Prompts →"));
    fireEvent.click(screen.getByText("← Back to event list"));
    const scrollIntoView = Element.prototype.scrollIntoView as ReturnType<typeof vi.fn>;
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    scrollTo(content(), 700);

    fireEvent.click(screen.getByText("Timeline"));
    fireEvent.click(screen.getByText("Prompts"));
    expect(screen.getByTestId("prompts-row-e3").getAttribute("data-focused")).toBe("true");
    expect(content().scrollTop).toBe(700);
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  describe("with rows laid out (jsdom has none: each row 35 px tall, the view 400 px from 100 px)", () => {
    const ROW = 35;
    const VIEW_TOP = 100;
    const VIEW_HEIGHT = 400;
    const rect = (top: number, height: number) =>
      ({ top, bottom: top + height, left: 0, right: 0, width: 0, height, x: 0, y: top, toJSON: () => ({}) }) as DOMRect;
    let layout: ReturnType<typeof vi.spyOn>;
    beforeEach(() => {
      layout = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
        if (this.dataset.testid === "session-drawer-tab-content") return rect(VIEW_TOP, VIEW_HEIGHT);
        const view = this.closest<HTMLElement>('[data-testid="session-drawer-tab-content"]');
        if (view && this.dataset.testid?.startsWith("prompts-row-")) {
          const rows = Array.from(view.querySelectorAll('[data-testid^="prompts-row-"]'));
          return rect(VIEW_TOP + rows.indexOf(this) * ROW - view.scrollTop, ROW);
        }
        return rect(0, 0);
      });
    });
    afterEach(() => {
      layout.mockRestore();
    });

    /** A captured LLM call, ``minute`` minutes into the run. */
    const call = (id: string, minute: number) => ({
      ...eventsWithContent[2]!,
      id,
      occurred_at: `2026-04-07T10:${String(minute).padStart(2, "0")}:00Z`,
    });
    const calls = (from: number, to: number) =>
      Array.from({ length: to - from + 1 }, (_, i) => call(`c${from + i}`, from + i));

    it("calls that arrive while a call is open: Back returns to that row, where it was, focused", () => {
      mockEventsOverride = [baseEvents[0]!, ...calls(1, 12)];
      const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      fireEvent.click(screen.getByText("Prompts"));
      scrollTo(content(), 140);
      // Newest first: c5 is the 8th row, 105 px from the view's top.
      const opened = screen.getByTestId("prompts-row-c5");
      expect(opened.getBoundingClientRect().top - VIEW_TOP).toBe(105);
      fireEvent.click(opened);

      // Three calls arrive at the list's top while c5 is open.
      mockEventsOverride = [baseEvents[0]!, ...calls(1, 15)];
      rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      fireEvent.click(screen.getByText("← Back to event list"));

      const row = screen.getByTestId("prompts-row-c5");
      expect(content().scrollTop).toBe(140 + 3 * ROW);
      expect(row.getBoundingClientRect().top - VIEW_TOP).toBe(105);
      expect(document.activeElement).toBe(row);
    });

    it("a row the restored offset leaves out of view is scrolled into view", () => {
      mockEventsOverride = [baseEvents[0]!, ...calls(1, 12)];
      render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      fireEvent.click(screen.getByText("Prompts"));
      scrollTo(content(), 140);
      fireEvent.click(screen.getByTestId("prompts-row-c5"));
      // The tab content shrank while the call was open (a resized
      // window): the row's old distance from the top is below the view.
      layout.mockImplementation(function (this: HTMLElement) {
        if (this.dataset.testid === "session-drawer-tab-content") return rect(VIEW_TOP, ROW * 2);
        const view = this.closest<HTMLElement>('[data-testid="session-drawer-tab-content"]');
        if (view && this.dataset.testid?.startsWith("prompts-row-")) {
          const rows = Array.from(view.querySelectorAll('[data-testid^="prompts-row-"]'));
          return rect(VIEW_TOP + rows.indexOf(this) * ROW - view.scrollTop, ROW);
        }
        return rect(0, 0);
      });
      fireEvent.click(screen.getByText("← Back to event list"));
      const row = screen.getByTestId("prompts-row-c5");
      expect(Element.prototype.scrollIntoView).toHaveBeenCalledWith({ block: "nearest" });
      expect(document.activeElement).toBe(row);
    });

    it("the opened call's row gone from the list: Back puts focus on the Prompts tab, never on the page", () => {
      mockEventsOverride = [baseEvents[0]!, ...calls(1, 12)];
      const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      fireEvent.click(screen.getByText("Prompts"));
      fireEvent.click(screen.getByTestId("prompts-row-c5"));

      mockEventsOverride = [baseEvents[0]!, ...calls(6, 12)];
      rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      fireEvent.click(screen.getByText("← Back to event list"));

      expect(screen.queryByTestId("prompts-row-c5")).toBeNull();
      expect(document.activeElement).toBe(screen.getByTestId("drawer-tab-prompts"));
      expect(document.activeElement).not.toBe(document.body);
    });
  });
});

describe("SessionDrawer — what is open belongs to its run", () => {
  /** The drawer of ``id``: the previous run's may still be animating out
   *  beside it. */
  const drawerOf = (id: string) =>
    within(document.querySelector<HTMLElement>(`[data-testid="session-drawer"][data-session-id="${id}"]`)!);

  beforeEach(() => {
    mockEventsOverride = eventsWithContent;
    Element.prototype.scrollIntoView = vi.fn();
  });

  it("a call open in the Prompts tab is closed when the drawer switches runs, and the tab stays", () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    fireEvent.click(screen.getByTestId("prompts-row-e3"));
    expect(screen.getByText("← Back to event list")).toBeInTheDocument();

    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    expect(drawerOf("s2").queryByText("← Back to event list")).toBeNull();
    // Its own list, on the tab the user was on; focus is not taken.
    expect(drawerOf("s2").getByTestId("prompts-row-e3")).not.toHaveFocus();

    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(drawerOf("s1").queryByText("← Back to event list")).toBeNull();
  });

  it("the row the Prompts list highlights is not highlighted in another run's list", () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getAllByTestId("event-row")[0]!);
    fireEvent.click(screen.getByText("View Prompts →"));
    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    expect(drawerOf("s2").getByTestId("prompts-row-e3")).not.toHaveAttribute("data-focused");
  });

  it("an event opened with Open full detail is closed when the drawer switches runs", () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getAllByTestId("event-row")[0]!);
    fireEvent.click(screen.getByTestId("open-full-detail"));
    expect(screen.getByTestId("back-to-session")).toBeInTheDocument();

    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    expect(drawerOf("s2").queryByTestId("back-to-session")).toBeNull();
    expect(drawerOf("s2").getByTestId("session-event-feed")).toBeInTheDocument();
  });

  it("Back from one run's event does not hide the event another run is opened on", () => {
    const { rerender } = render(
      <SessionDrawer sessionId="s1" onClose={() => {}} directEventDetail={baseEvents[1]} />,
    );
    fireEvent.click(screen.getByTestId("back-to-session"));
    expect(screen.queryByTestId("back-to-session")).toBeNull();

    rerender(
      <SessionDrawer sessionId="s2" onClose={() => {}} directEventDetail={{ ...baseEvents[1]!, id: "e9", session_id: "s2" }} />,
    );
    expect(drawerOf("s2").getByTestId("back-to-session")).toBeInTheDocument();
  });

  it("a live update of the same run leaves the open call open", () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} version={0} />);
    fireEvent.click(screen.getByText("Prompts"));
    fireEvent.click(screen.getByTestId("prompts-row-e3"));
    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} version={1} />);
    expect(screen.getByText("← Back to event list")).toBeInTheDocument();
  });
});

describe("SessionDrawer — another event of the same run opens after Back", () => {
  const first = baseEvents[0]!;
  const second = baseEvents[1]!;

  it("the next circle's event opens, and Back closes that one too", () => {
    // As Fleet does: Back clears the event it passed.
    function Host({ event }: { event: typeof first | null }) {
      const [passed, setPassed] = useState(event);
      return (
        <>
          <button onClick={() => setPassed(second)}>second circle</button>
          <SessionDrawer
            sessionId="s1"
            onClose={() => {}}
            directEventDetail={passed}
            onClearDirectEvent={() => setPassed(null)}
          />
        </>
      );
    }
    render(<Host event={first} />);
    fireEvent.click(screen.getByTestId("back-to-session"));
    expect(screen.getByTestId("session-event-feed")).toBeInTheDocument();

    for (let round = 0; round < 2; round++) {
      fireEvent.click(screen.getByText("second circle"));
      expect(screen.getByTestId("back-to-session")).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("back-to-session"));
      expect(screen.queryByTestId("back-to-session")).toBeNull();
    }
  });

  it("Back holds for a caller that keeps passing the same event", () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} directEventDetail={first} />);
    fireEvent.click(screen.getByTestId("back-to-session"));
    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} directEventDetail={{ ...first }} />);
    expect(screen.queryByTestId("back-to-session")).toBeNull();
  });
});

describe("SessionDrawer — Stop Agent belongs to its run", () => {
  const panelOf = (id: string) =>
    within(document.querySelector<HTMLElement>(`[data-testid="session-drawer"][data-session-id="${id}"]`)!);
  const mockCreateDirective = createDirective as ReturnType<typeof vi.fn>;

  function confirmStop() {
    fireEvent.click(screen.getByTestId("session-drawer-stop-agent"));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Stop Agent" }));
  }

  it("a refused stop's message does not show under the next run", async () => {
    mockCreateDirective.mockRejectedValueOnce(new Error("refused"));
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    confirmStop();
    expect(await screen.findByText("refused")).toBeInTheDocument();

    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    expect(panelOf("s2").queryByText("refused")).toBeNull();
    expect(panelOf("s2").getByTestId("session-drawer-stop-agent")).toBeInTheDocument();
  });

  it("a refused stop's message is in the dialog, and in the drawer once it closes", async () => {
    const reason = "session_id must be a UUID";
    mockCreateDirective.mockRejectedValueOnce(new Error(reason));
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    confirmStop();
    const dialog = within(screen.getByRole("dialog"));
    expect(await dialog.findByRole("alert")).toHaveTextContent(reason);

    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(panelOf("s1").getByText(reason)).toBeInTheDocument();
  });

  it("its Shutdown pending timer goes with the drawer", async () => {
    const set = vi.spyOn(globalThis, "setTimeout");
    const clear = vi.spyOn(globalThis, "clearTimeout");
    try {
      const { unmount } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
      confirmStop();
      expect(await screen.findByTestId("shutdown-pending-indicator")).toBeInTheDocument();
      const started = set.mock.calls.findIndex(([, delay]) => delay === SUCCESS_MESSAGE_DISPLAY_MS);
      expect(started).toBeGreaterThanOrEqual(0);
      const timer = set.mock.results[started]!.value;
      expect(clear).not.toHaveBeenCalledWith(timer);
      unmount();
      expect(clear).toHaveBeenCalledWith(timer);
    } finally {
      set.mockRestore();
      clear.mockRestore();
    }
  });

  it("a run stopped just before does not make the next one read Shutdown pending", async () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    confirmStop();
    expect(await screen.findByTestId("shutdown-pending-indicator")).toBeInTheDocument();

    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    expect(panelOf("s2").queryByTestId("shutdown-pending-indicator")).toBeNull();
    expect(panelOf("s2").getByTestId("session-drawer-stop-agent")).toBeInTheDocument();
  });

  it("a stop refused after the switch says nothing under the next run", async () => {
    let refuse: (e: Error) => void = () => {};
    mockCreateDirective.mockReturnValueOnce(new Promise((_, reject) => (refuse = reject)));
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    confirmStop();
    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    await act(async () => refuse(new Error("refused late")));
    expect(panelOf("s2").queryByText("refused late")).toBeNull();
  });

  it("the confirm dialog closes with its run, does not come back with it, and leaves focus in the next run", async () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("session-drawer-stop-agent"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(screen.getByRole("group", { name: "Run s2" })).toHaveFocus());

    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("SessionDrawer — keyboard focus stays in the drawer", () => {
  function openDetailOf(row: number) {
    fireEvent.click(screen.getAllByTestId("event-row")[row]!);
    const open = screen.getByTestId("open-full-detail");
    open.focus();
    fireEvent.click(open);
  }

  it("Open full detail → takes focus to Back to run, and that returns it to the same control", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    openDetailOf(0);
    const back = screen.getByTestId("back-to-session");
    expect(back).toHaveFocus();
    fireEvent.click(back);
    expect(screen.getByTestId("open-full-detail")).toHaveFocus();
  });

  it("Back to run returns the Timeline to where it was left", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const content = screen.getByTestId("session-drawer-tab-content");
    content.scrollTop = 240;
    fireEvent.scroll(content);
    openDetailOf(0);
    fireEvent.click(screen.getByTestId("back-to-session"));
    expect(screen.getByTestId("session-drawer-tab-content").scrollTop).toBe(240);
  });

  it("an event opened from outside the drawer takes no focus, and Back to run puts it on the selected tab", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} directEventDetail={baseEvents[1]} />);
    const back = screen.getByTestId("back-to-session");
    expect(back).not.toHaveFocus();
    back.focus();
    fireEvent.click(back);
    expect(screen.getByTestId("drawer-tab-timeline")).toHaveFocus();
  });

  it("a run switch from inside the drawer takes focus to the next run's panel, also on a quick return", () => {
    const { rerender } = render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    screen.getByTestId("drawer-tab-prompts").focus();
    rerender(<SessionDrawer sessionId="s2" onClose={() => {}} />);
    expect(screen.getByRole("group", { name: "Run s2" })).toHaveFocus();
    // The first run's panel is still sliding out: it comes back as it is.
    rerender(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByRole("group", { name: "Run s1" })).toHaveFocus();
  });

  it("a run switch from outside the drawer leaves focus where it is", () => {
    const page = (id: string) => (
      <>
        <button>a run in the table</button>
        <SessionDrawer sessionId={id} onClose={() => {}} />
      </>
    );
    const { rerender } = render(page("s1"));
    const outside = screen.getByText("a run in the table");
    outside.focus();
    rerender(page("s2"));
    expect(outside).toHaveFocus();
  });
});

describe("SessionDrawer — closing returns keyboard focus to what opened it", () => {
  const page = (id: string | null, { link = true } = {}) => (
    <>
      <button>a row of the table</button>
      <button>another row</button>
      {link && <button>View entire run →</button>}
      <SessionDrawer sessionId={id} onClose={() => {}} />
    </>
  );

  it("to the control that had focus when it opened, also after a run switch inside it", () => {
    const { rerender } = render(page(null));
    screen.getByText("another row").focus();
    const opener = screen.getByText("a row of the table");
    opener.focus();
    rerender(page("s1"));
    expect(opener).toHaveFocus();
    screen.getByTestId("drawer-tab-prompts").focus();
    rerender(page("s2"));
    within(screen.getByRole("group", { name: "Run s2" })).getByTestId("session-drawer-close").focus();
    rerender(page(null));
    expect(opener).toHaveFocus();
  });

  it("to what had focus before it, when the control that opened it has gone", () => {
    const { rerender } = render(page(null));
    const row = screen.getByText("a row of the table");
    row.focus();
    screen.getByText("View entire run →").focus();
    rerender(page("s1", { link: false }));
    screen.getByTestId("session-drawer-close").focus();
    rerender(page(null, { link: false }));
    expect(row).toHaveFocus();
  });

  it("leaves focus that is outside the drawer where it is", () => {
    const { rerender } = render(page("s1"));
    const outside = screen.getByText("another row");
    outside.focus();
    rerender(page(null));
    expect(outside).toHaveFocus();
  });
});

describe("SessionDrawer — opening a call keeps keyboard focus in the drawer", () => {
  beforeEach(() => {
    mockEventsOverride = eventsWithContent;
    Element.prototype.scrollIntoView = vi.fn();
  });

  it("a call opened from the Prompts list takes focus to its Back button", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    const row = screen.getByTestId("prompts-row-e3");
    row.focus();
    fireEvent.click(row);
    expect(screen.getByRole("button", { name: "← Back to event list" })).toHaveFocus();
  });

  it("a call opened with the Timeline's View Prompts → does too", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getAllByTestId("event-row")[0]!);
    const open = screen.getByText("View Prompts →");
    open.focus();
    fireEvent.click(open);
    expect(screen.getByRole("button", { name: "← Back to event list" })).toHaveFocus();
  });

  it("returning to the Prompts tab with a call open leaves focus on the tab", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByText("Prompts"));
    fireEvent.click(screen.getByTestId("prompts-row-e3"));
    fireEvent.click(screen.getByText("Timeline"));
    const tab = screen.getByTestId("drawer-tab-prompts");
    tab.focus();
    fireEvent.click(tab);
    expect(screen.getByRole("button", { name: "← Back to event list" })).toBeInTheDocument();
    expect(tab).toHaveFocus();
  });
});

describe("SessionDrawer pagination", () => {
  beforeEach(() => {
    mockSessionOverride = {};
    mockEventsOverride = null;
    mockAttachments = [];
    mockFetchOlderEvents.mockReset();
    mockFetchOlderEvents.mockResolvedValue({
      events: [],
      total: 0,
      limit: 50,
      offset: 0,
      has_more: false,
    });
    mockInvalidateSessionCache.mockReset();
  });

  it("renders the events-limit pill with 50 and 100 and 100 selected by default", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("events-limit-pills")).toBeInTheDocument();
    const pill100 = screen.getByTestId("events-limit-pill-100");
    const pill50 = screen.getByTestId("events-limit-pill-50");
    expect(pill100).toHaveAttribute("aria-pressed", "true");
    expect(pill50).toHaveAttribute("aria-pressed", "false");
  });

  it("changing the pill invalidates the cache and moves selection", () => {
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("events-limit-pill-50"));
    expect(mockInvalidateSessionCache).toHaveBeenCalledWith("s1");
    expect(screen.getByTestId("events-limit-pill-50")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("show-older button is hidden when the initial fetch returns fewer than the cap", () => {
    // baseEvents (2 events) is well under the default cap of 100, so
    // the seed effect in SessionDrawer sets hasMoreOlder=false and
    // the button never renders.
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.queryByTestId("show-older-events")).not.toBeInTheDocument();
  });

  it("show-older button appears when the initial fetch saturates the cap", () => {
    // Fabricate 100 events so the seed effect treats has-more as true.
    const saturated = Array.from({ length: 100 }, (_, i) => ({
      id: `bulk-${i}`,
      session_id: "s1",
      flavor: "test",
      event_type: "post_call" as const,
      model: "claude-sonnet-4-20250514",
      tokens_input: 10,
      tokens_output: 5,
      tokens_total: 15,
      latency_ms: 100,
      tool_name: null,
      has_content: false,
      occurred_at: new Date(1700000000000 + i * 1000).toISOString(),
    }));
    mockEventsOverride = saturated;
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(screen.getByTestId("show-older-events")).toBeInTheDocument();
  });

  it("clicking show-older calls fetchOlderEvents with the oldest visible event as the cursor", async () => {
    // Drawer is cache-aware. The cache read path prefers eventsCache
    // over data.events, so we seed it with a saturated list and pull
    // the oldest occurred_at from index 0 to assert the cursor.
    const { eventsCache } = await import("@/hooks/useSessionEvents");
    const saturated = Array.from({ length: 100 }, (_, i) => ({
      id: `sat-${i}`,
      session_id: "s1",
      flavor: "test",
      event_type: "post_call" as const,
      model: "claude-sonnet-4-20250514",
      tokens_input: 10,
      tokens_output: 5,
      tokens_total: 15,
      latency_ms: 100,
      tool_name: null,
      has_content: false,
      occurred_at: new Date(1700000000000 + i * 1000).toISOString(),
    }));
    eventsCache.set("s1", saturated);
    mockEventsOverride = saturated;

    mockFetchOlderEvents.mockResolvedValueOnce({
      events: [],
      total: 0,
      limit: 100,
      offset: 0,
      has_more: false,
    });

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("show-older-events"));

    await waitFor(() => {
      expect(mockFetchOlderEvents).toHaveBeenCalledTimes(1);
    });
    const [sid, cursor, limit] = mockFetchOlderEvents.mock.calls[0];
    expect(sid).toBe("s1");
    expect(cursor).toMatchObject({ occurred_at: saturated[0].occurred_at, id: saturated[0].id });
    expect(limit).toBe(100);

    eventsCache.delete("s1");
  });

  it("among events that share the oldest timestamp, the cursor is the one with the smallest id", async () => {
    // The server orders ties by id and the keyset resumes strictly
    // after the cursor row, so the cursor must be the tie's first row
    // in that order even when the cache holds the tie in another order
    // (live events are appended as they arrive).
    const { eventsCache } = await import("@/hooks/useSessionEvents");
    const tieAt = new Date(1700000000000).toISOString();
    const saturated = Array.from({ length: 100 }, (_, i) => ({
      id: `sat-${String(99 - i).padStart(2, "0")}`,
      session_id: "s1",
      flavor: "test",
      event_type: "post_call" as const,
      model: "claude-sonnet-4-20250514",
      tokens_input: 10,
      tokens_output: 5,
      tokens_total: 15,
      latency_ms: 100,
      tool_name: null,
      has_content: false,
      // The first three share one timestamp, in descending id order.
      occurred_at: i < 3 ? tieAt : new Date(1700000000000 + i * 1000).toISOString(),
    }));
    eventsCache.set("s1", saturated);
    mockEventsOverride = saturated;
    mockFetchOlderEvents.mockResolvedValueOnce({
      events: [],
      total: 0,
      limit: 100,
      offset: 0,
      has_more: false,
    });

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("show-older-events"));

    await waitFor(() => {
      expect(mockFetchOlderEvents).toHaveBeenCalledTimes(1);
    });
    const [, cursor] = mockFetchOlderEvents.mock.calls[0];
    // sat-99, sat-98, sat-97 share the timestamp; sat-97 sorts first.
    expect(cursor).toMatchObject({ occurred_at: tieAt, id: "sat-97" });

    eventsCache.delete("s1");
  });

  it("merging paginated results dedupes by event id and keeps ASC order", async () => {
    const { eventsCache } = await import("@/hooks/useSessionEvents");
    // Seed the cache with two events, occurred_at T+10 and T+11.
    const t10 = new Date(1700000000000).toISOString();
    const t11 = new Date(1700000000000 + 1000).toISOString();
    const head = [
      { id: "head-1", session_id: "s1", flavor: "test", event_type: "session_start" as const, model: null, tokens_input: null, tokens_output: null, tokens_total: null, latency_ms: null, tool_name: null, has_content: false, occurred_at: t10 },
      { id: "head-2", session_id: "s1", flavor: "test", event_type: "post_call" as const, model: "claude-sonnet-4-20250514", tokens_input: 10, tokens_output: 5, tokens_total: 15, latency_ms: 100, tool_name: null, has_content: false, occurred_at: t11 },
    ];
    // Saturate so the show-older button renders.
    const filler = Array.from({ length: 98 }, (_, i) => ({
      id: `fill-${i}`,
      session_id: "s1",
      flavor: "test",
      event_type: "post_call" as const,
      model: "claude-sonnet-4-20250514",
      tokens_input: 10,
      tokens_output: 5,
      tokens_total: 15,
      latency_ms: 100,
      tool_name: null,
      has_content: false,
      occurred_at: new Date(1700000000000 + 2000 + i * 1000).toISOString(),
    }));
    const seeded = [...head, ...filler];
    eventsCache.set("s1", seeded);
    mockEventsOverride = seeded;

    // Server returns one new older event (t09) plus a duplicate of
    // head-1 the merge must drop.
    const t09 = new Date(1700000000000 - 1000).toISOString();
    mockFetchOlderEvents.mockResolvedValueOnce({
      events: [
        { id: "older-1", session_id: "s1", flavor: "test", event_type: "session_start", model: null, tokens_input: null, tokens_output: null, tokens_total: null, latency_ms: null, tool_name: null, has_content: false, occurred_at: t09 },
        { ...head[0] }, // duplicate id
      ],
      total: 2,
      limit: 100,
      offset: 0,
      has_more: false,
    });

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    fireEvent.click(screen.getByTestId("show-older-events"));

    await waitFor(() => {
      const merged = eventsCache.get("s1")!;
      // Seeded 100 + 1 new = 101 (dup dropped).
      expect(merged).toHaveLength(101);
      // ASC sort: index 0 is the new older event.
      expect(merged[0].id).toBe("older-1");
      expect(merged[0].occurred_at).toBe(t09);
    });

    eventsCache.delete("s1");
  });

  it("show-older hides when the server reports has_more=false", async () => {
    const { eventsCache } = await import("@/hooks/useSessionEvents");
    const saturated = Array.from({ length: 100 }, (_, i) => ({
      id: `sat2-${i}`,
      session_id: "s1",
      flavor: "test",
      event_type: "post_call" as const,
      model: "claude-sonnet-4-20250514",
      tokens_input: 10,
      tokens_output: 5,
      tokens_total: 15,
      latency_ms: 100,
      tool_name: null,
      has_content: false,
      occurred_at: new Date(1700000000000 + i * 1000).toISOString(),
    }));
    eventsCache.set("s1", saturated);
    mockEventsOverride = saturated;
    mockFetchOlderEvents.mockResolvedValueOnce({
      events: [],
      total: 0,
      limit: 100,
      offset: 0,
      has_more: false,
    });

    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const button = screen.getByTestId("show-older-events");
    fireEvent.click(button);

    await waitFor(() => {
      expect(screen.queryByTestId("show-older-events")).not.toBeInTheDocument();
    });

    eventsCache.delete("s1");
  });
});


// -----------------------------------------------------------------------
// MCP failure surfacing on event-feed rows
//
// Guarded regression: the drawer's event feed rendered every MCP row in the
// family colour (cyan / green / purple) regardless of success vs.
// failure. An operator scanning the list could not tell a successful
// mcp_tool_call from a failed one without expanding the row to read
// MCPEventDetails. The EventErrorIndicator component restores parity
// with the Investigate session-row dot for llm_error: a small
// AlertCircle inline immediately after the badge whenever
// payload.error is populated.
// -----------------------------------------------------------------------

describe("SessionDrawer MCP error surfacing", () => {
  beforeEach(() => {
    mockSessionOverride = {};
    mockEventsOverride = null;
    mockCustomDirectives = [];
    mockAttachments = [];
    vi.clearAllMocks();
  });

  it("renders an inline error indicator on a failed mcp_tool_call row", () => {
    mockEventsOverride = [
      ...baseEvents,
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      ({
        id: "e-mcp-err",
        session_id: "s1",
        flavor: "test",
        event_type: "mcp_tool_call",
        model: null,
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        latency_ms: null,
        tool_name: "echo",
        has_content: false,
        occurred_at: "2026-04-07T10:05:00Z",
        payload: {
          server_name: "demo",
          transport: "stdio",
          error: {
            error_type: "connection_closed",
            error_class: "McpError",
            message: "stream closed before response",
          },
        },
      } as any),
    ];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    const indicator = screen.getByTestId("mcp-error-indicator-e-mcp-err");
    expect(indicator).toBeInTheDocument();
    expect(indicator.getAttribute("aria-label")).toContain("MCP call failed");
    expect(indicator.getAttribute("aria-label")).toContain(
      "stream closed before response",
    );
  });

  it("omits the indicator on a successful mcp_tool_call row", () => {
    mockEventsOverride = [
      ...baseEvents,
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      ({
        id: "e-mcp-ok",
        session_id: "s1",
        flavor: "test",
        event_type: "mcp_tool_call",
        model: null,
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        latency_ms: null,
        tool_name: "echo",
        has_content: false,
        occurred_at: "2026-04-07T10:05:00Z",
        payload: {
          server_name: "demo",
          transport: "stdio",
          arguments: { text: "hi" },
        },
      } as any),
    ];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    expect(
      screen.queryByTestId("mcp-error-indicator-e-mcp-ok"),
    ).not.toBeInTheDocument();
  });

  it("omits the indicator on non-MCP events even when they carry an error field", () => {
    mockEventsOverride = [
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      ({
        id: "e-llm-err",
        session_id: "s1",
        flavor: "test",
        event_type: "llm_error",
        model: "claude-sonnet-4-20250514",
        tokens_input: null,
        tokens_output: null,
        tokens_total: null,
        latency_ms: 120,
        tool_name: null,
        has_content: false,
        occurred_at: "2026-04-07T10:05:00Z",
        payload: {
          error: { error_type: "rate_limit", error_class: "RateLimitError", message: "x" },
        },
      } as any),
    ];
    render(<SessionDrawer sessionId="s1" onClose={() => {}} />);
    // The LLM_ERROR row's existing rendering is the entire-row red
    // colour family — the new MCP indicator is intentionally MCP-
    // only and must NOT decorate llm_error rows.
    expect(
      screen.queryByTestId("mcp-error-indicator-e-llm-err"),
    ).not.toBeInTheDocument();
  });
});
