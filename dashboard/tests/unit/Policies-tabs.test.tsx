// Tests for the unified Policies page parent. Tab state
// lives in the URL query param (?policy=mcp deep-links MCP
// Protection; default / no-param is Token Budget). Mocks the API
// helpers used by both sub-tabs so these tests stay focused on
// the routing logic and don't trigger network roundtrips.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";

const fetchPoliciesMock = vi.fn();
const deletePolicyMock = vi.fn();

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<Record<string, unknown>>("@/lib/api");
  const stubGlobal = {
    id: "global-policy",
    scope: "global",
    scope_value: null,
    mode: "blocklist",
    block_on_uncertainty: false,
    created_at: "2026-05-07T00:00:00Z",
    updated_at: "2026-05-07T00:00:00Z",
    entries: [],
  };
  return {
    ...actual,
    fetchPolicies: (...args: unknown[]) => fetchPoliciesMock(...args),
    deletePolicy: (...args: unknown[]) => deletePolicyMock(...args),
    fetchGlobalMCPPolicy: vi.fn().mockResolvedValue(stubGlobal),
    fetchFlavors: vi.fn().mockResolvedValue([]),
    fetchFlavorMCPPolicy: vi.fn().mockResolvedValue(null),
  };
});

import { ApiError } from "@/lib/api";
import { Policies } from "@/pages/Policies";

beforeEach(() => {
  vi.clearAllMocks();
  fetchPoliciesMock.mockResolvedValue([]);
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("Policies (unified Token Budget + MCP Protection sub-tabs)", () => {
  it("renders Token Budget content by default when no query param is set", async () => {
    render(
      <MemoryRouter initialEntries={["/policies"]}>
        <Policies />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("policies-tab-token-budget")).toBeTruthy();
    expect(screen.getByTestId("policies-tab-mcp-protection")).toBeTruthy();
    await waitFor(() => {
      expect(
        screen.getByTestId("policies-tab-token-budget-content"),
      ).toBeTruthy();
    });
  });

  it("marks MCP Protection trigger as active when ?policy=mcp", async () => {
    render(
      <MemoryRouter initialEntries={["/policies?policy=mcp"]}>
        <Policies />
      </MemoryRouter>,
    );
    // Radix Tabs sets data-state="active" on the active trigger.
    // This is the cheapest reliable signal that the URL deep-link
    // landed on the right sub-tab without depending on Radix's
    // mount semantics for inactive content.
    await waitFor(() => {
      expect(
        screen
          .getByTestId("policies-tab-mcp-protection")
          .getAttribute("data-state"),
      ).toBe("active");
    });
    expect(
      screen
        .getByTestId("policies-tab-token-budget")
        .getAttribute("data-state"),
    ).toBe("inactive");
  });

  it("renders both TabsTrigger handles regardless of initial URL", () => {
    render(
      <MemoryRouter initialEntries={["/policies"]}>
        <Policies />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("policies-tab-token-budget").textContent).toBe(
      "Token Budget",
    );
    expect(screen.getByTestId("policies-tab-mcp-protection").textContent).toBe(
      "MCP Protection",
    );
  });
});

// Click-driven tab switch (URL update from setSearchParams) is
// verified via Chrome;
// jsdom + Radix Tabs + MemoryRouter useSearchParams-update doesn't
// always re-render the data-state attribute synchronously enough
// for a deterministic assertion. The two passing cases above lock
// the URL → render contract; live navigation closes the loop.

describe("TokenBudgetTab Create Policy CTA visibility", () => {
  it("hides the header Create button when no policies exist (empty state owns the CTA)", async () => {
    fetchPoliciesMock.mockResolvedValue([]);
    render(
      <MemoryRouter initialEntries={["/policies"]}>
        <Policies />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(
        screen.getByTestId("policy-table-empty-create"),
      ).toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("policies-token-budget-create-header"),
    ).not.toBeInTheDocument();
    // Sanity: only one "Create Policy" button in the entire page.
    expect(screen.getAllByRole("button", { name: "Create Policy" })).toHaveLength(1);
  });

  it("shows only the header Create button when policies exist (no empty state)", async () => {
    fetchPoliciesMock.mockResolvedValue([
      {
        id: "p1",
        scope: "org",
        scope_value: "",
        token_limit: 1000,
        warn_at_pct: 80,
        degrade_at_pct: null,
        degrade_to: null,
        block_at_pct: 100,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      },
    ]);
    render(
      <MemoryRouter initialEntries={["/policies"]}>
        <Policies />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(
        screen.getByTestId("policies-token-budget-create-header"),
      ).toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("policy-table-empty-create"),
    ).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Create Policy" })).toHaveLength(1);
  });
});

describe("deleting a token policy", () => {
  it.each([
    [400, "policy id must be a UUID", "policy id must be a UUID"],
    [500, "internal server error", "Failed to delete policy"],
  ])("a %i shows above the table as the user can act on it", async (status, reason, shown) => {
    fetchPoliciesMock.mockResolvedValue([
      {
        id: "p1",
        scope: "org",
        scope_value: "",
        token_limit: 100,
        warn_at_pct: null,
        degrade_at_pct: null,
        degrade_to: null,
        block_at_pct: null,
        created_at: "2026-05-07T00:00:00Z",
        updated_at: "2026-05-07T00:00:00Z",
      },
    ]);
    deletePolicyMock.mockRejectedValueOnce(new ApiError(status, "DELETE /v1/policies/p1", reason));
    render(
      <MemoryRouter initialEntries={["/policies"]}>
        <Policies />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText(shown)).toBeInTheDocument();
  });
});
