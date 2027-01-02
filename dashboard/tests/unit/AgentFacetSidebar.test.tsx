import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import { AgentFacetSidebar } from "@/components/agents/AgentFacetSidebar";
import { EMPTY_FILTER } from "@/lib/agents-filter";
import { ClientType } from "@/lib/agent-identity";
import type { AgentFacet } from "@/lib/types";
import { AA_NORMAL_TEXT, paintRatio, readThemeTokens, textPaints, THEMES } from "./support/theme-contrast";

const TOKENS = readThemeTokens();

/** The facets as the API sends them, by parameter name: ``[value, count]``. */
function facetsOf(
  values: Record<string, [string, number][]>,
  more: Record<string, number> = {},
): Record<string, AgentFacet> {
  return Object.fromEntries(
    Object.entries({ state: [["active", 1]], agent_type: [["coding", 1]], client_type: [["claude_code", 1]], ...values }).map(
      ([key, entries]) => [
        key,
        {
          values: (entries as [string, number][]).map(([value, count]) => ({ value, count })),
          more: more[key] ?? 0,
        },
      ],
    ),
  );
}

describe("AgentFacetSidebar", () => {
  it("renders the sidebar container", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByTestId("agents-facet-sidebar")).toBeInTheDocument();
  });

  it("renders the STATE, AGENT TYPE and CLIENT facet groups", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByTestId("agent-filter-state-group"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-filter-agent-type-group"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-filter-client-type-group"),
    ).toBeInTheDocument();
  });

  it("renders every state entry", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    for (const s of ["active", "idle", "stale", "lost", "closed"]) {
      expect(
        screen.getByTestId(`agent-filter-state-${s}`),
      ).toBeInTheDocument();
    }
  });

  it("renders the agent-type and client-type entries", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByTestId("agent-filter-agent-type-coding"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-filter-agent-type-production"),
    ).toBeInTheDocument();
    // The client facet lists only client types some agent carries.
    expect(
      screen.getByTestId("agent-filter-client-type-claude_code"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("agent-filter-client-type-flightdeck_sensor"),
    ).toBeNull();
  });

  it("lists the client types present in the data, in registry order, and none reserved", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({
          client_type: [["flightdeck_sensor", 3], ["codex", 1], ["claude_code", 1]],
        })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    const group = screen.getByTestId("agent-filter-client-type-group");
    const ids = Array.from(
      group.querySelectorAll('[data-testid^="agent-filter-client-type-"]'),
    )
      .map((el) => el.getAttribute("data-testid"))
      .filter((id) => id !== "agent-filter-client-type-group");
    expect(ids).toEqual([
      "agent-filter-client-type-claude_code",
      "agent-filter-client-type-flightdeck_sensor",
      "agent-filter-client-type-codex",
    ]);
    expect(screen.queryByTestId("agent-filter-client-type-cursor")).toBeNull();
  });

  it("keeps a selected client type listed when no agent carries it", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={{ ...EMPTY_FILTER, clientTypes: new Set([ClientType.FlightdeckSensor]) }}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByTestId("agent-filter-client-type-flightdeck_sensor"),
    ).toBeInTheDocument();
  });

  it("renders a per-chip icon testid for every facet dimension", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({ framework: [["langchain", 1]] })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    // Each chip carries its dimension's icon/pill under an
    // agent-facet-icon-<dimension>-<value> testid — the prop the
    // FacetEntry threads into FacetIcon / AgentTypeBadge /
    // ClientTypePill / FrameworkPill. E2E T90 asserts the same on
    // the live page; this is the fast-feedback unit guard.
    for (const sel of [
      "agent-facet-icon-state-active",
      "agent-facet-icon-agent_type-coding",
      "agent-facet-icon-client_type-claude_code",
      "agent-facet-icon-framework-langchain",
    ]) {
      expect(
        document.querySelector(`[data-testid="${sel}"]`),
        `${sel} must be emitted`,
      ).not.toBeNull();
    }
  });

  it("shows an absolute per-value count on each entry", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({ state: [["active", 2], ["closed", 1]] })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(
      within(screen.getByTestId("agent-filter-state-active")).getByText("2"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("agent-filter-state-closed")).getByText("1"),
    ).toBeInTheDocument();
    // No agent is idle — the entry still renders with a zero count.
    expect(
      within(screen.getByTestId("agent-filter-state-idle")).getByText("0"),
    ).toBeInTheDocument();
  });

  it("fires onChange and toggles the value when a state entry is clicked", () => {
    const onChange = vi.fn();
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={EMPTY_FILTER}
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByTestId("agent-filter-state-active"));
    expect(onChange).toHaveBeenCalledTimes(1);
    const next = onChange.mock.calls[0]![0] as typeof EMPTY_FILTER;
    expect(next.states.has("active")).toBe(true);
  });

  it("reflects the active selection via data-active", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={{ ...EMPTY_FILTER, states: new Set(["active"]) }}
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByTestId("agent-filter-state-active")).toHaveAttribute(
      "data-active",
      "true",
    );
    expect(screen.getByTestId("agent-filter-state-idle")).toHaveAttribute(
      "data-active",
      "false",
    );
  });

  it("keeps an active entry's count readable on its tint in both themes", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({ state: [["active", 2]] })}
        filter={{ ...EMPTY_FILTER, states: new Set(["active"]) }}
        onChange={vi.fn()}
      />,
    );
    const count = textPaints(screen.getByTestId("agent-filter-state-active")).at(-1)!;
    expect(count.text).toBe("2");
    for (const theme of THEMES) {
      expect(paintRatio(TOKENS[theme], count), theme).toBeGreaterThanOrEqual(AA_NORMAL_TEXT);
    }
  });

  it("hides the framework group when no agent declares a framework", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({})}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("agent-filter-framework-group")).toBeNull();
  });

  it("renders a framework entry per distinct recent-session framework", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({ framework: [["crewai", 1], ["langchain", 1]] })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByTestId("agent-filter-framework-group"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-filter-framework-crewai"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-filter-framework-langchain"),
    ).toBeInTheDocument();
  });

  it("toggles a framework into the filter set when its entry is clicked", () => {
    const onChange = vi.fn();
    render(
      <AgentFacetSidebar
        facets={facetsOf({ framework: [["langgraph", 1]] })}
        filter={EMPTY_FILTER}
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByTestId("agent-filter-framework-langgraph"));
    expect(onChange).toHaveBeenCalledTimes(1);
    const next = onChange.mock.calls[0]![0] as typeof EMPTY_FILTER;
    expect(next.frameworks.has("langgraph")).toBe(true);
  });

  it("says how many values a group leaves out, and where to look for them", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf(
          { framework: [["langchain", 9]], hostname: [["build-1", 4]], os: [["Linux", 9]] },
          { framework: 2, hostname: 1200 },
        )}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByTestId("agent-filter-framework-more")).toHaveTextContent("2 more, use the search");
    expect(screen.getByTestId("agent-filter-hostname-more")).toHaveTextContent("1200 more, use the search");
    expect(screen.queryByTestId("agent-filter-os-more")).toBeNull();
  });

  it("offers the states and the agent types before the first answer", () => {
    render(<AgentFacetSidebar facets={{}} filter={EMPTY_FILTER} onChange={vi.fn()} />);
    expect(within(screen.getByTestId("agent-filter-state-active")).getByText("0")).toBeInTheDocument();
    expect(screen.getByTestId("agent-filter-agent-type-coding")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-filter-hostname-group")).toBeNull();
  });
});

// ---- runtime-context groups ----

describe("AgentFacetSidebar — runtime-context groups", () => {
  it("renders the HOST / USER / OS / ARCH / GIT BRANCH / GIT REPO / ORCHESTRATION / PYTHON / PROCESS groups when at least one agent carries a value", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({
          hostname: [["worker-1", 1]],
          user: [["alice", 1]],
          os: [["Linux", 1]],
          arch: [["arm64", 1]],
          git_branch: [["main", 1]],
          git_repo: [["flightdeck", 1]],
          orchestration: [["kubernetes", 1]],
          python_version: [["3.12", 1]],
          process_name: [["main.py", 1]],
        })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    for (const suffix of [
      "hostname",
      "user",
      "os",
      "arch",
      "git_branch",
      "git_repo",
      "orchestration",
      "python_version",
      "process_name",
    ]) {
      expect(
        screen.getByTestId(`agent-filter-${suffix}-group`),
      ).toBeInTheDocument();
    }
  });

  it("hides runtime-context groups that no agent populates", () => {
    // Mirror the FRAMEWORK group's empty behaviour: a dimension
    // with no values across the roster collapses entirely instead
    // of rendering an empty group header.
    render(
      <AgentFacetSidebar
        facets={facetsOf({
          hostname: [["h", 1]],
          user: [["u", 1]],
          os: [],
          arch: [],
          git_branch: [],
          git_repo: [],
          orchestration: [],
          python_version: [],
          process_name: [],
        })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByTestId("agent-filter-hostname-group"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-filter-user-group"),
    ).toBeInTheDocument();
    for (const suffix of [
      "os",
      "arch",
      "git_branch",
      "git_repo",
      "orchestration",
      "python_version",
      "process_name",
    ]) {
      expect(
        screen.queryByTestId(`agent-filter-${suffix}-group`),
      ).not.toBeInTheDocument();
    }
  });

  it("renders each unique value once per group with the correct count", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({ os: [["Linux", 2], ["Darwin", 1]] })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    expect(
      within(screen.getByTestId("agent-filter-os-Linux")).getByText("2"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("agent-filter-os-Darwin")).getByText("1"),
    ).toBeInTheDocument();
  });

  it("clicking an OS entry toggles oss in the filter via onChange", () => {
    const onChange = vi.fn();
    render(
      <AgentFacetSidebar
        facets={facetsOf({ os: [["Linux", 1]] })}
        filter={EMPTY_FILTER}
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByTestId("agent-filter-os-Linux"));
    expect(onChange).toHaveBeenCalledTimes(1);
    const next = onChange.mock.calls[0]![0] as typeof EMPTY_FILTER;
    expect(next.oss.has("Linux")).toBe(true);
  });

  it("clicking a git_branch entry toggles gitBranches in the filter via onChange", () => {
    const onChange = vi.fn();
    render(
      <AgentFacetSidebar
        facets={facetsOf({ git_branch: [["main", 1]] })}
        filter={EMPTY_FILTER}
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByTestId("agent-filter-git_branch-main"));
    expect(onChange).toHaveBeenCalledTimes(1);
    const next = onChange.mock.calls[0]![0] as typeof EMPTY_FILTER;
    expect(next.gitBranches.has("main")).toBe(true);
  });

  it("uses the shared FacetIcon (same icons as /events) for each runtime-context dimension", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({
          hostname: [["worker-1", 1]],
          user: [["alice", 1]],
          os: [["Linux", 1]],
          arch: [["arm64", 1]],
          git_branch: [["main", 1]],
          git_repo: [["flightdeck", 1]],
          orchestration: [["kubernetes", 1]],
          python_version: [["3.12", 1]],
          process_name: [["main.py", 1]],
        })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    // FacetIcon emits a testid wrapper around the resolved icon —
    // its presence proves the sidebar wired the shared component
    // (so a future change to /events icon mapping flows through).
    expect(
      screen.getByTestId("agent-facet-icon-hostname-worker-1"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-facet-icon-user-alice"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("agent-facet-icon-os-Linux")).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-facet-icon-arch-arm64"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-facet-icon-git_branch-main"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-facet-icon-git_repo-flightdeck"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-facet-icon-orchestration-kubernetes"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-facet-icon-python_version-3.12"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("agent-facet-icon-process_name-main.py"),
    ).toBeInTheDocument();
  });

  it("lists the values in the order the API sends them", () => {
    render(
      <AgentFacetSidebar
        facets={facetsOf({ git_branch: [["main", 2], ["alpha", 1], ["feature-z", 1]] })}
        filter={EMPTY_FILTER}
        onChange={vi.fn()}
      />,
    );
    const group = screen.getByTestId("agent-filter-git_branch-group");
    const rows = within(group).getAllByRole("button");
    expect(rows[0]!.getAttribute("data-testid")).toBe(
      "agent-filter-git_branch-main",
    );
    expect(rows[1]!.getAttribute("data-testid")).toBe(
      "agent-filter-git_branch-alpha",
    );
    expect(rows[2]!.getAttribute("data-testid")).toBe(
      "agent-filter-git_branch-feature-z",
    );
  });
});
