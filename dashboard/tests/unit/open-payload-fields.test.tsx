import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { EventDetailDrawer } from "@/components/fleet/EventDetailDrawer";
import { EventRow } from "@/components/session/EventRow";
import type { AgentEvent } from "@/lib/types";

// Ingestion checks the type of most payload fields, but these hold whatever
// JSON a client sent. Whatever that is, the event's row and its drawer open.

vi.mock("@/lib/api", () => ({
  fetchEventContent: vi.fn(() => Promise.resolve(null)),
  fetchSession: vi.fn(() => Promise.resolve({ session: null, events: [] })),
}));

afterEach(cleanup);

/** An object JavaScript cannot turn into text: String() of it throws. */
const NO_TEXT: unknown = JSON.parse('{"toString":"x","valueOf":"y"}');
const VALUES: unknown[] = [NO_TEXT, [NO_TEXT], { a: 1 }, ["a", null], 7, true, "", "text", null];

const DECISION = { policy_id: "local", scope: "org", decision: "warn", reason: "r" };
const ORPHANED = { count: 1, affected_policies: ["p"], sample_entry_ids: ["e"] };
const SNAPSHOT = {
  token_budget: { policy_id: "p", scope: "org" },
  mcp: { global_policy_id: "g", flavor_policy_id: "f", flavor: "x" },
};
const LLM_ERROR = {
  error_type: "timeout",
  provider: "openai",
  http_status: 500,
  provider_error_code: "c",
  error_message: "m",
  request_id: "r",
  retry_after: 1,
  is_retryable: true,
};
const MCP_ERROR = { error_type: "e", error_class: "c", message: "m", code: 1, data: null };
const RATE_LIMIT = { ratelimit_remaining_tokens: 1, ratelimit_limit_tokens: 100, other: "x" };

/** One event type, a full payload, and the paths in it that take any JSON. */
const CASES: [type: string, payload: Record<string, unknown>, paths: string[]][] = [
  ["tool_call", { error: { ...MCP_ERROR, interrupted: false } }, paths("error", MCP_ERROR, "interrupted")],
  ["llm_error", { error: LLM_ERROR }, paths("error", LLM_ERROR).filter((p) => p !== "error" && p !== "error.error_type")],
  ["directive_result", { directive_name: "d", error: MCP_ERROR }, ["error", "error.error_type"]],
  ["mcp_tool_call", { error: MCP_ERROR }, paths("error", MCP_ERROR)],
  ["mcp_tool_call", { arguments: { a: 1 }, result: "r" }, ["arguments", "result"]],
  ["mcp_resource_read", { content: "c" }, ["content"]],
  ["mcp_prompt_get", { rendered: [{ role: "user", content: "c" }] }, ["rendered"]],
  ["mcp_server_name_changed", { policy_entries_orphaned: ORPHANED }, paths("policy_entries_orphaned", ORPHANED).slice(1)],
  ["post_call", { provider_metadata: RATE_LIMIT }, paths("provider_metadata", RATE_LIMIT).slice(1)],
  [
    "session_start",
    { policy_snapshot: SNAPSHOT },
    [...paths("policy_snapshot.token_budget", SNAPSHOT.token_budget), ...paths("policy_snapshot.mcp", SNAPSHOT.mcp)],
  ],
  ...["policy_decision", "policy_decision_pre", "policy_decision_post", "policy_decision_at_attach"].map(
    (field): (typeof CASES)[number] => [
      field === "policy_decision_pre" ? "pre_call" : field === "policy_decision_post" ? "post_call" : "session_end",
      { [field]: DECISION },
      paths(field, DECISION, "matched_entry_label", "decision_path"),
    ],
  ),
];

/** ``root`` and each of its fields, as dotted paths. */
function paths(root: string, fields: object, ...more: string[]): string[] {
  return [root, ...[...Object.keys(fields), ...more].map((key) => `${root}.${key}`)];
}

/** A copy of ``payload`` with ``value`` at the dotted ``path``. */
function withValue(payload: Record<string, unknown>, path: string, value: unknown): Record<string, unknown> {
  const copy = structuredClone(payload);
  const keys = path.split(".");
  const last = keys.pop()!;
  const holder = keys.reduce<Record<string, unknown>>((o, key) => o[key] as Record<string, unknown>, copy);
  holder[last] = value;
  return copy;
}

const event = (type: string, payload: Record<string, unknown>): AgentEvent =>
  ({
    id: "e1",
    session_id: "00000000-0000-0000-0000-000000000001",
    flavor: "f",
    event_type: type,
    model: null,
    tokens_input: null,
    tokens_output: null,
    tokens_total: null,
    latency_ms: null,
    tool_name: "t",
    has_content: false,
    occurred_at: "2026-12-28T10:00:00Z",
    payload,
  }) as unknown as AgentEvent;

/** Open every "details" accordion on the screen. */
function openAccordions() {
  for (const toggle of document.querySelectorAll("[data-testid*='-details-toggle-']")) fireEvent.click(toggle);
}

describe("a payload field that takes any JSON", () => {
  it.each(CASES.flatMap(([type, payload, at]) => at.map((path) => [type, path, payload] as const)))(
    "%s: whatever %s holds, the row and the drawer open",
    (type, path, payload) => {
      for (const value of VALUES) {
        const shown = event(type, withValue(payload, path, value));
        render(<EventRow event={shown} isExpanded onToggleExpand={() => {}} />);
        openAccordions();
        expect(screen.getByTestId("event-row-detail"), JSON.stringify(value)).toBeInTheDocument();
        cleanup();
        render(<EventDetailDrawer event={shown} onClose={() => {}} />);
        openAccordions();
        expect(screen.getByTestId("detail-summary"), JSON.stringify(value)).toBeInTheDocument();
        cleanup();
      }
    },
  );
});
