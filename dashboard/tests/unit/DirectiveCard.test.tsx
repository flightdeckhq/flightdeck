import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { DirectiveCard } from "@/components/directives/DirectiveCard";
import { SUCCESS_MESSAGE_DISPLAY_MS } from "@/lib/constants";
import type { CustomDirective } from "@/lib/types";

// Mock the API module so tests assert on the outgoing trigger payload
// without going through the real fetch / NATS / worker path.
vi.mock("@/lib/api", () => ({
  // POST /v1/directives answers with the last row and how many rows
  // the request created (X-Directive-Count).
  triggerCustomDirective: vi.fn(() =>
    Promise.resolve({ directive: { id: "dir-1" }, count: 1 }),
  ),
}));

import { triggerCustomDirective } from "@/lib/api";
const mockTrigger = triggerCustomDirective as ReturnType<typeof vi.fn>;

const rotateModel: CustomDirective = {
  id: "cd-1",
  fingerprint: "fp-abc",
  name: "rotate-model",
  description: "Rotate the active model mid-session",
  flavor: "research-agent",
  parameters: [
    {
      name: "target_model",
      type: "string",
      description: "Model to switch to",
      options: ["gpt-4o", "claude-sonnet-4-20250514"],
      required: true,
      default: null,
    },
    {
      name: "reason",
      type: "string",
      description: "Reason for rotation",
      options: [],
      required: false,
      default: "",
    },
    {
      name: "dry_run",
      type: "boolean",
      description: "Simulate without applying",
      options: [],
      required: false,
      default: false,
    },
    {
      name: "priority",
      type: "integer",
      description: "Priority level",
      options: [],
      required: false,
      default: 1,
    },
    {
      name: "weight",
      type: "float",
      description: "Sampling weight",
      options: [],
      required: false,
      default: 0.5,
    },
  ],
  registered_at: "2026-04-07T10:00:00Z",
  last_seen_at: "2026-04-07T12:00:00Z",
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe("DirectiveCard", () => {
  it("renders directive name, description, and every parameter", () => {
    render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
    expect(screen.getByText("rotate-model")).toBeInTheDocument();
    expect(screen.getByText(/Rotate the active model/)).toBeInTheDocument();
    // Each parameter renders its label text next to its input. The
    // Radix Select on `target_model` renders as a combobox so we
    // assert on the label text instead of the wiring.
    expect(screen.getByText("target_model")).toBeInTheDocument();
    expect(screen.getByText("reason")).toBeInTheDocument();
    expect(screen.getByText("dry_run")).toBeInTheDocument();
    expect(screen.getByText("priority")).toBeInTheDocument();
    expect(screen.getByText("weight")).toBeInTheDocument();
  });

  it("integer parameter renders a number input", () => {
    render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
    const input = screen.getByLabelText("priority") as HTMLInputElement;
    expect(input.type).toBe("number");
  });

  it("float parameter renders a number input with decimal step", () => {
    render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
    const input = screen.getByLabelText("weight") as HTMLInputElement;
    expect(input.type).toBe("number");
    expect(input.step).toBe("0.01");
  });

  it("boolean parameter renders a checkbox", () => {
    render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
    const checkbox = screen.getByLabelText("dry_run") as HTMLInputElement;
    expect(checkbox.type).toBe("checkbox");
  });

  it("Run button triggers the directive with session_id when provided", async () => {
    render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
    fireEvent.click(screen.getByTestId("directive-run-rotate-model"));
    await waitFor(() => {
      expect(mockTrigger).toHaveBeenCalledTimes(1);
    });
    const call = mockTrigger.mock.calls[0][0];
    expect(call.directive_name).toBe("rotate-model");
    expect(call.fingerprint).toBe("fp-abc");
    expect(call.session_id).toBe("sess-1");
    // flavor must NOT be set when session_id is — they're mutually
    // exclusive per the ingestion API contract.
    expect(call.flavor).toBeUndefined();
  });

  it("Run button label switches based on sessionId vs agentId", () => {
    const { rerender } = render(
      <DirectiveCard directive={rotateModel} sessionId="sess-1" />,
    );
    expect(
      screen.getByTestId("directive-run-rotate-model").textContent,
    ).toContain("this run");

    rerender(
      <DirectiveCard directive={rotateModel} agentId="agent-1" />,
    );
    expect(
      screen.getByTestId("directive-run-rotate-model").textContent,
    ).toContain("this agent's runs");
  });

  it("shows inline error when the trigger API fails", async () => {
    mockTrigger.mockRejectedValueOnce(new Error("boom"));
    render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
    fireEvent.click(screen.getByTestId("directive-run-rotate-model"));
    await waitFor(() => {
      expect(screen.getByText("boom")).toBeInTheDocument();
    });
  });

  it("with agentId, sends to the agent's runs of the directive's own flavor", async () => {
    // The Fleet row: the directive reaches this agent's live runs under
    // the flavor that registered it, never another agent's run that
    // shares the flavor. A flavor-only request would reach those.
    mockTrigger.mockResolvedValueOnce({ directive: { id: "dir-9" }, count: 3 });
    render(<DirectiveCard directive={rotateModel} agentId="agent-1" />);
    const run = screen.getByTestId("directive-run-rotate-model");
    expect(run.textContent).toBe("Trigger on this agent's runs");
    fireEvent.click(run);
    await waitFor(() => {
      expect(mockTrigger).toHaveBeenCalledTimes(1);
    });
    const call = mockTrigger.mock.calls[0]![0];
    expect(call.agent_id).toBe("agent-1");
    expect(call.flavor).toBe("research-agent");
    expect(call.session_id).toBeUndefined();
    // The confirmation names the count the API returned.
    expect(await screen.findByTestId("directive-sent-rotate-model")).toHaveTextContent(
      "Directive sent to 3 runs",
    );
  });

  it("a session target's confirmation names no count", async () => {
    render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
    fireEvent.click(screen.getByTestId("directive-run-rotate-model"));
    expect(await screen.findByTestId("directive-sent-rotate-model")).toHaveTextContent(
      /^Directive sent$/,
    );
    const call = mockTrigger.mock.calls[0]![0];
    expect(call.session_id).toBe("sess-1");
    expect(call.agent_id).toBeUndefined();
    expect(call.flavor).toBeUndefined();
  });

  it("takes its confirmation away after a moment, and leaves no timer when it goes first", async () => {
    vi.useFakeTimers();
    try {
      const { unmount } = render(<DirectiveCard directive={rotateModel} sessionId="sess-1" />);
      const send = async () => {
        fireEvent.click(screen.getByTestId("directive-run-rotate-model"));
        await act(async () => {});
      };
      await send();
      expect(screen.getByRole("status")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(SUCCESS_MESSAGE_DISPLAY_MS));
      expect(screen.queryByRole("status")).toBeNull();
      await send();
      expect(vi.getTimerCount()).toBe(1);
      unmount();
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows the API's reason when no run of the agent can take it", async () => {
    mockTrigger.mockRejectedValueOnce(
      new Error("no live session of this agent can take this directive"),
    );
    render(<DirectiveCard directive={rotateModel} agentId="agent-1" />);
    fireEvent.click(screen.getByTestId("directive-run-rotate-model"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "no live session of this agent can take this directive",
    );
  });

  it.each(["string", "integer", "float", "boolean"] as const)(
    "opens when the registered default of a %s parameter is any JSON",
    (type) => {
      const defaults: unknown[] = [JSON.parse('{"toString":"x"}'), [JSON.parse('{"toString":"x"}')], { a: 1 }, [1], true, "x"];
      for (const value of defaults) {
        for (const options of [[], ["a"]]) {
          const parameter = { name: "p", type, description: "", options, required: false, default: value };
          const { unmount } = render(
            <DirectiveCard directive={{ ...rotateModel, parameters: [parameter] }} agentId="agent-1" />,
          );
          expect(screen.getByTestId("directive-run-rotate-model")).toBeInTheDocument();
          unmount();
        }
      }
    },
  );
});
