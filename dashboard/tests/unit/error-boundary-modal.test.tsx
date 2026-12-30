import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ContainedSwimlaneModal } from "@/components/agents/ContainedSwimlaneModal";
import { logRenderError } from "@/components/ui/error-boundary";
import type { AgentSummary } from "@/lib/types";

// The per-agent swimlane modal as it is mounted: a fault in it costs its
// content, and it still closes. Its three mounts are in
// error-boundary-pages.test.tsx and error-boundary-drawers.test.tsx.

const h = vi.hoisted(() => ({ broken: new Set<string>() }));

vi.mock("@/components/agents/PerAgentSwimlaneModal", () => ({
  PerAgentSwimlaneModal: ({ agent }: { agent: { agent_id: string } | null }) => {
    if (agent && h.broken.has(agent.agent_id)) throw new Error("a modal that cannot be drawn");
    return agent && <p>lanes of {agent.agent_id}</p>;
  },
}));

beforeEach(() => {
  h.broken.clear();
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

const NOTICE = "This part could not be shown.";
const agent = (id: string) => ({ agent_id: id, agent_name: id }) as AgentSummary;
const page = (id: string | null, onClose = () => {}) => (
  <>
    <p>the page</p>
    <ContainedSwimlaneModal agent={id === null ? null : agent(id)} onClose={onClose} />
  </>
);
const mount = (ui: React.ReactElement) => render(ui, { onCaughtError: logRenderError });

describe("the per-agent swimlane modal", () => {
  it("is itself while it can be drawn, and shows nothing while closed", () => {
    const { rerender } = mount(page("one"));
    expect(screen.getByText("lanes of one")).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();
    rerender(page(null));
    expect(screen.queryByText("lanes of one")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("a fault costs its content: what opened it stays, and Try again draws it once the cause is gone", () => {
    h.broken.add("one");
    mount(page("one"));
    expect(screen.getByRole("dialog", { name: "Swimlane" })).toHaveTextContent(NOTICE);
    expect(screen.getByText("the page")).toBeInTheDocument();
    h.broken.clear();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByText("lanes of one")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("closes from its button and with Escape, and another agent is drawn", () => {
    h.broken.add("one");
    const onClose = vi.fn();
    const { rerender } = mount(page("one", onClose));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(2);
    rerender(page(null, onClose));
    expect(screen.queryByRole("dialog")).toBeNull();
    rerender(page("two", onClose));
    expect(screen.getByText("lanes of two")).toBeInTheDocument();
  });
});
