import "@testing-library/jest-dom/vitest";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { EventRow } from "@/components/session/EventRow";
import type { AgentEvent } from "@/lib/types";

const call: AgentEvent = {
  id: "e1",
  session_id: "s1",
  flavor: "research-agent",
  event_type: "post_call",
  model: "claude-sonnet-4-5-20250929",
  tokens_input: 74000,
  tokens_output: 107,
  tokens_total: 74107,
  latency_ms: 2300,
  tool_name: null,
  has_content: false,
  framework: null,
  client_type: null,
  agent_type: null,
  occurred_at: "2026-12-26T10:00:00Z",
  payload: {
    streaming: { ttft_ms: 935, final_outcome: "completed" } as never,
    provider_metadata: { output_tokens_source: "split" },
  },
};

describe("EventRow's line", () => {
  it("cuts its text when it is longer than the row, never the logo or the streaming pill", () => {
    render(<EventRow event={call} isExpanded={false} onToggleExpand={() => {}} />);
    const text = screen.getByTestId("event-row-detail");
    const line = "claude-sonnet-4-5-20250929 · TTFT 935ms · 74,107 tok · 2300ms · output estimated";
    expect(text).toHaveTextContent(line);
    expect(text).toHaveClass("truncate");
    // The whole line stays readable on hover.
    expect(text.parentElement).toHaveAttribute("title", line);
    expect(text.previousElementSibling).toHaveClass("shrink-0");
    expect(screen.getByTestId("stream-badge-e1")).toHaveClass("shrink-0");
  });
});
