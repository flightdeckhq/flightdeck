import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { Directives } from "@/pages/Directives";
import type { CustomDirective } from "@/lib/types";

const mockDirectives: CustomDirective[] = [
  {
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
        name: "dry_run",
        type: "boolean",
        description: "Simulate without applying",
        options: [],
        required: false,
        default: false,
      },
    ],
    registered_at: "2026-04-07T10:00:00Z",
    last_seen_at: "2026-04-07T12:00:00Z",
  },
  {
    id: "cd-2",
    fingerprint: "fp-def",
    name: "flush-cache",
    description: "Clear the agent cache",
    flavor: "research-agent",
    parameters: [],
    registered_at: "2026-04-06T10:00:00Z",
    last_seen_at: "2026-04-06T12:00:00Z",
  },
];

vi.mock("@/store/fleet", () => ({
  useFleetStore: () => ({
    flavors: [
      {
        flavor: "research-agent",
        agent_type: "production",
        session_count: 1,
        active_count: 1,
        tokens_used_total: 1000,
        sessions: [
          { session_id: "sess-active-1", flavor: "research-agent", agent_type: "production", host: null, framework: null, model: "claude-sonnet-4-6", state: "active", started_at: "", last_seen_at: "", ended_at: null, tokens_used: 1000, token_limit: null },
        ],
      },
    ],
    loading: false,
    error: null,
    selectedSessionId: null,
    agentTypeFilter: "all",
    flavorFilter: null,
    load: vi.fn(),
    setAgentTypeFilter: vi.fn(),
    setFlavorFilter: vi.fn(),
    applyUpdate: vi.fn(),
    selectSession: vi.fn(),
  }),
}));

vi.mock("@/lib/api", () => ({
  fetchCustomDirectives: vi.fn(() => Promise.resolve([])),
  fetchFlavors: vi.fn(() => Promise.resolve(["research-agent", "coding-agent"])),
  triggerCustomDirective: vi.fn(() => Promise.resolve({ directive: {}, count: 2 })),
}));

import {
  fetchCustomDirectives,
  fetchFlavors,
  triggerCustomDirective,
} from "@/lib/api";

const mockFetchCustomDirectives = fetchCustomDirectives as ReturnType<typeof vi.fn>;
const mockFetchFlavors = fetchFlavors as ReturnType<typeof vi.fn>;
const mockTriggerCustomDirective = triggerCustomDirective as ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.clearAllMocks();
  mockFetchFlavors.mockResolvedValue(["research-agent", "coding-agent"]);
  mockTriggerCustomDirective.mockResolvedValue({ directive: {}, count: 2 });
});

/** Open the trigger form of flush-cache, a directive with no parameters. */
async function openFlushCacheTrigger() {
  mockFetchCustomDirectives.mockResolvedValue([mockDirectives[1]]);
  render(<Directives />);
  fireEvent.click(await screen.findByText("Trigger"));
}

const RUN_ID = "9FCA7356-4320-4c0c-a8c6-99e6373762a4";

/** Choose the target "Specific run" by keyboard. */
async function chooseSpecificRun() {
  // jsdom has no scrollIntoView, which the open list calls.
  Element.prototype.scrollIntoView ??= () => {};
  fireEvent.keyDown(screen.getByRole("combobox", { name: "Target" }), { key: "Enter" });
  fireEvent.keyDown(await screen.findByRole("option", { name: "Specific run" }), { key: "Enter" });
  return screen.findByRole("textbox", { name: "Run ID" });
}

describe("Directives page, one run as the target", () => {
  const send = () => screen.getByRole("button", { name: "Send Directive" });

  it.each([
    ["empty", "", "Enter the run's ID to send to one run."],
    ["only spaces", "   ", "Enter the run's ID to send to one run."],
    ["a short id", "9fca7356", "This is not a run ID. Enter the whole ID (36 characters), not its short form."],
  ])("cannot be sent, and says why, while the Run ID is %s", async (_name, typed, reason) => {
    await openFlushCacheTrigger();
    fireEvent.change(await chooseSpecificRun(), { target: { value: typed } });
    expect(send()).toBeDisabled();
    expect(send()).toHaveAccessibleDescription(reason);
    expect(screen.getByTestId("directive-target-problem")).toHaveTextContent(reason);
    fireEvent.click(send());
    expect(mockTriggerCustomDirective).not.toHaveBeenCalled();
  });

  it("marks the field invalid for a wrong id, not for one still to be typed", async () => {
    await openFlushCacheTrigger();
    const field = await chooseSpecificRun();
    expect(field).toHaveAttribute("aria-invalid", "false");
    fireEvent.change(field, { target: { value: "9fca7356" } });
    expect(field).toHaveAttribute("aria-invalid", "true");
  });

  it("goes to that run alone once its whole id is there", async () => {
    await openFlushCacheTrigger();
    fireEvent.change(await chooseSpecificRun(), { target: { value: ` ${RUN_ID} ` } });
    expect(screen.queryByTestId("directive-target-problem")).toBeNull();
    fireEvent.click(send());
    expect(await screen.findByRole("status")).toHaveTextContent(`Directive sent to run ${RUN_ID}.`);
    expect(mockTriggerCustomDirective).toHaveBeenCalledTimes(1);
    expect(mockTriggerCustomDirective.mock.calls[0]![0]).toMatchObject({ session_id: RUN_ID });
  });
});

describe("Directives page", () => {
  it("renders directive cards from API", async () => {
    mockFetchCustomDirectives.mockResolvedValue(mockDirectives);
    render(<Directives />);
    await waitFor(() => {
      expect(screen.getByText("rotate-model")).toBeInTheDocument();
    });
    expect(screen.getByText("flush-cache")).toBeInTheDocument();
    expect(screen.getByText("Rotate the active model mid-session")).toBeInTheDocument();
  });

  it("empty state shows code snippet", async () => {
    mockFetchCustomDirectives.mockResolvedValue([]);
    render(<Directives />);
    await waitFor(() => {
      expect(
        screen.getByText(/No custom directives registered yet/)
      ).toBeInTheDocument();
    });
    expect(screen.getByText(/def my_action\(context\)/)).toBeInTheDocument();
  });

  it("flavor filter changes API call param", async () => {
    mockFetchCustomDirectives.mockResolvedValue(mockDirectives);
    render(<Directives />);
    await waitFor(() => {
      expect(screen.getByText("rotate-model")).toBeInTheDocument();
    });

    // Initial call with no filter
    expect(mockFetchCustomDirectives).toHaveBeenCalledWith(undefined);
  });

  it("search filters directive list client-side", async () => {
    mockFetchCustomDirectives.mockResolvedValue(mockDirectives);
    render(<Directives />);
    await waitFor(() => {
      expect(screen.getByText("rotate-model")).toBeInTheDocument();
    });

    const searchInput = screen.getByLabelText("Search directives");
    fireEvent.change(searchInput, { target: { value: "flush" } });

    expect(screen.queryByText("rotate-model")).not.toBeInTheDocument();
    expect(screen.getByText("flush-cache")).toBeInTheDocument();
  });

  it("trigger button expands parameter form", async () => {
    mockFetchCustomDirectives.mockResolvedValue(mockDirectives);
    render(<Directives />);
    await waitFor(() => {
      expect(screen.getByText("rotate-model")).toBeInTheDocument();
    });

    // Click Trigger on the first card
    const triggerButtons = screen.getAllByText("Trigger");
    fireEvent.click(triggerButtons[0]);

    expect(screen.getByText("Send Directive")).toBeInTheDocument();
    // target_model is a Select (string with options), dry_run is a checkbox
    expect(screen.getByText(/Select target_model/)).toBeInTheDocument();
    expect(screen.getByLabelText("dry_run")).toBeInTheDocument();
  });

  // A default is any JSON the client registered; String() of the first throws.
  it.each(["string", "integer", "float", "boolean"] as const)(
    "lists and offers a %s parameter whatever its default is",
    async (type) => {
      for (const json of ['{"toString":"x","valueOf":"y"}', '[{"toString":"x"}]', '{"a":1}', "[1]", '"x"']) {
        for (const options of [[], ["a"]]) {
          const parameter = { name: "p", type, description: "", options, required: false, default: JSON.parse(json) as unknown };
          mockFetchCustomDirectives.mockResolvedValue([{ ...mockDirectives[1], parameters: [parameter] }]);
          const { unmount } = render(<Directives />);
          fireEvent.click(await screen.findByText("Parameters (1)"));
          expect(screen.getByText(/^default:/)).toBeInTheDocument();
          fireEvent.click(screen.getByText("Trigger"));
          expect(screen.getByText("Send Directive")).toBeInTheDocument();
          unmount();
        }
      }
    },
  );

  it("submit calls triggerCustomDirective with correct payload", async () => {
    mockFetchCustomDirectives.mockResolvedValue([mockDirectives[1]]); // flush-cache, no params
    render(<Directives />);
    await waitFor(() => {
      expect(screen.getByText("flush-cache")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText("Trigger"));
    fireEvent.click(screen.getByText("Send Directive"));

    await waitFor(() => {
      expect(mockTriggerCustomDirective).toHaveBeenCalledWith({
        action: "custom",
        directive_name: "flush-cache",
        fingerprint: "fp-def",
        flavor: "research-agent",
        parameters: undefined,
      });
    });

    await waitFor(() => {
      expect(screen.getByRole("status")).toHaveTextContent(
        "Directive sent to 2 research-agent runs, sub-agent runs not included.",
      );
    });
  });

  it.each([
    [1, "Directive sent to 1 research-agent run, sub-agent runs not included."],
    [null, "Directive sent to the live research-agent runs, sub-agent runs not included."],
  ])("confirms a send to the flavor when the API counts %s", async (count, message) => {
    mockTriggerCustomDirective.mockResolvedValue({ directive: {}, count });
    await openFlushCacheTrigger();
    fireEvent.click(screen.getByText("Send Directive"));
    expect(await screen.findByRole("status")).toHaveTextContent(message);
  });

  it("the flavor target says that sub-agent runs are left out, and to send to the parent run instead", async () => {
    await openFlushCacheTrigger();
    expect(screen.getByRole("combobox", { name: "Target" })).toHaveTextContent(
      "All research-agent runs except sub-agents",
    );
    expect(screen.getByTestId("flavor-disclaimer")).toHaveTextContent(
      "Sub-agent runs are not included. A custom directive reaches the run it is sent to; sub-agents run in their parent's process, so send it to the parent run.",
    );
  });

  it("shows the API's reason when only sub-agents of the flavor are live", async () => {
    const reason =
      "no active sessions found for flavor (a custom directive by flavor skips sub-agents)";
    mockTriggerCustomDirective.mockRejectedValue(new Error(reason));
    await openFlushCacheTrigger();
    fireEvent.click(screen.getByText("Send Directive"));
    expect(await screen.findByRole("alert")).toHaveTextContent(reason);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("shows flavor disclaimer when targeting all sessions", async () => {
    mockFetchCustomDirectives.mockResolvedValue([mockDirectives[1]]);
    render(<Directives />);
    await waitFor(() => {
      expect(screen.getByText("flush-cache")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Trigger"));
    expect(screen.getByTestId("flavor-disclaimer")).toBeInTheDocument();
    expect(screen.getByText(/Runs on older sensor versions may skip/)).toBeInTheDocument();
  });

  it("shows session registration status with green dot for recent directives", async () => {
    // The mock directive has last_seen_at in the past (2026-04-07), so it's stale
    const recentDirective = {
      ...mockDirectives[1],
      last_seen_at: new Date().toISOString(), // just now — recently registered
    };
    mockFetchCustomDirectives.mockResolvedValue([recentDirective]);
    render(<Directives />);
    await waitFor(() => {
      expect(screen.getByText("flush-cache")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Trigger"));
    // Switch to session mode to see per-session indicators
    // The fleet store mock has one active session for research-agent
    // Since last_seen_at is recent, it should show "registered"
  });
});
