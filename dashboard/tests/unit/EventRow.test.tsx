import "@testing-library/jest-dom/vitest";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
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

  it("lets a signal's line take more than one line, in a row that grows with it", () => {
    const turn: AgentEvent = {
      ...call,
      event_type: "session_signal",
      model: null,
      payload: {
        signal: "turn_ended",
        signal_data: { outcome: "success", duration_ms: 765_000, model_turns: 28, cost_reported: 1.23 },
      },
    };
    render(<EventRow event={turn} isExpanded={false} onToggleExpand={() => {}} />);
    const text = screen.getByTestId("event-row-detail");
    expect(text).toHaveTextContent("turn ended · 12m 45s · 28 model turns · $1.23 reported");
    expect(text).toHaveClass("line-clamp-4");
    expect(text).not.toHaveClass("truncate");
    const row = screen.getByTestId("event-row");
    expect(row).toHaveClass("min-h-8");
    expect(row).not.toHaveClass("h-8");
  });
});

describe("EventRow for the keyboard and assistive technology", () => {
  it("is a button that says whether its details are open and which element they are", () => {
    const toggled = vi.fn();
    const { rerender } = render(<EventRow event={call} isExpanded={false} onToggleExpand={toggled} />);
    const row = screen.getByRole("button", { name: /74,107 tok/ });
    expect(row).toBe(screen.getByTestId("event-row"));
    expect(row).toHaveAttribute("aria-expanded", "false");
    expect(row).not.toHaveAttribute("aria-controls");
    fireEvent.click(row);
    expect(toggled).toHaveBeenCalledWith("e1");

    rerender(<EventRow event={call} isExpanded onToggleExpand={toggled} />);
    expect(row).toHaveAttribute("aria-expanded", "true");
    const details = document.getElementById(row.getAttribute("aria-controls")!);
    expect(details).toHaveTextContent("Model");
    // The details and their own controls are beside the button, not in it.
    expect(row).not.toContainElement(details);
  });
});

describe("an expanded session_signal whose client names what every object has", () => {
  // Parsed, as the API's answer is: a literal's `__proto__` is not a key.
  const signal = (data: string): AgentEvent => ({
    ...call,
    event_type: "session_signal",
    model: null,
    payload: { signal: "turn_ended", signal_data: JSON.parse(data) },
  });

  it.each(["__proto__", "constructor", "toString", "hasOwnProperty"])("shows %s as a key and as a value", (name) => {
    const { unmount } = render(
      <EventRow event={signal(`{"${name}":"x"}`)} isExpanded onToggleExpand={() => {}} />,
    );
    // An unknown key is listed under its own name.
    expect(screen.getByText(name).nextElementSibling).toHaveTextContent(/^x$/);
    unmount();

    render(<EventRow event={signal(`{"cost_source":"${name}"}`)} isExpanded onToggleExpand={() => {}} />);
    expect(screen.getByText("Cost source").nextElementSibling).toHaveTextContent(name);
  });
});
