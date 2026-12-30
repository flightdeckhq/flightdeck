import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import App from "@/App";
import { logRenderError } from "@/components/ui/error-boundary";

// A fault in a routed page: the application's shell stays, and another
// route is drawn.

const h = vi.hoisted(() => ({ broken: false }));

vi.mock("@/pages/Agents", () => ({
  Agents: () => {
    if (h.broken) throw new Error("a page that cannot be drawn");
    return <p>the agents page</p>;
  },
}));
vi.mock("@/pages/Fleet", () => ({ Fleet: () => <p>the fleet page</p> }));
vi.mock("@/pages/Investigate", () => ({ Investigate: () => null }));
vi.mock("@/pages/Policies", () => ({ Policies: () => <p>the policies page</p> }));
vi.mock("@/pages/Directives", () => ({ Directives: () => null }));
vi.mock("@/pages/Analytics", () => ({ Analytics: () => null }));
vi.mock("@/pages/Settings", () => ({ Settings: () => null }));
vi.mock("@/components/agents/AgentDrawer", () => ({ AgentDrawer: () => null }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  fetchRecentAgents: vi.fn(async () => ({ agents: [] })),
}));

beforeEach(() => {
  h.broken = true;
  vi.spyOn(console, "error").mockImplementation(() => {});
  window.history.replaceState(null, "", "/agents");
});
afterEach(() => {
  vi.restoreAllMocks();
});

const mount = () => render(<App />, { onCaughtError: logRenderError });
const nav = () => screen.getByRole("navigation");

describe("a page that cannot be drawn", () => {
  it("costs the page: the navigation, the search and the theme switch stay", async () => {
    mount();
    expect(screen.getByRole("alert")).toHaveTextContent("This page could not be shown.");
    expect(within(nav()).getByRole("link", { name: "Policies" })).toBeInTheDocument();
    expect(within(nav()).getByRole("button", { name: /Switch to/ })).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("nav-search-trigger"));
    expect(await screen.findByRole("textbox", { name: "Search" })).toBeInTheDocument();
  });

  it("another route is drawn, and coming back is a fresh try", () => {
    mount();
    fireEvent.click(within(nav()).getByRole("link", { name: "Policies" }));
    expect(screen.getByText("the policies page")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    h.broken = false;
    fireEvent.click(within(nav()).getByRole("link", { name: "Agents" }));
    expect(screen.getByText("the agents page")).toBeInTheDocument();
  });

  it("Try again draws the page once the cause is gone", () => {
    mount();
    h.broken = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByText("the agents page")).toBeInTheDocument();
  });
});
