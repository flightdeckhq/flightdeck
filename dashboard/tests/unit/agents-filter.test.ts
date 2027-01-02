import { describe, it, expect } from "vitest";
import { EMPTY_FILTER, filterParams, toggleFilterValue } from "@/lib/agents-filter";

describe("toggleFilterValue", () => {
  it("adds a missing value", () => {
    const next = toggleFilterValue(new Set<string>(), "active");
    expect(next.has("active")).toBe(true);
  });

  it("removes an existing value", () => {
    const next = toggleFilterValue(new Set(["active"]), "active");
    expect(next.has("active")).toBe(false);
  });

  it("returns a new Set (referential change for React)", () => {
    const input = new Set(["active"]);
    const output = toggleFilterValue(input, "idle");
    expect(output).not.toBe(input);
  });
});

describe("filterParams", () => {
  it("is empty without a filter", () => {
    expect(filterParams(EMPTY_FILTER)).toEqual({});
  });

  it("names every dimension as the API does, and sends each selected value whole", () => {
    expect(
      filterParams({
        states: new Set(["active", "lost"]),
        agentTypes: new Set(["coding"]),
        clientTypes: new Set(["claude_code"]),
        frameworks: new Set(["crewai"]),
        hostnames: new Set(["h, 1"]),
        users: new Set(["ana"]),
        oss: new Set(["Linux"]),
        archs: new Set(["arm64"]),
        gitBranches: new Set(["feat/a", "main"]),
        gitRepos: new Set(["r"]),
        orchestrations: new Set(["kubernetes"]),
        pythonVersions: new Set(["3.12"]),
        processNames: new Set(["main.py"]),
      }),
    ).toEqual({
      state: ["active", "lost"],
      agent_type: ["coding"],
      client_type: ["claude_code"],
      framework: ["crewai"],
      hostname: ["h, 1"],
      user: ["ana"],
      os: ["Linux"],
      arch: ["arm64"],
      git_branch: ["feat/a", "main"],
      git_repo: ["r"],
      orchestration: ["kubernetes"],
      python_version: ["3.12"],
      process_name: ["main.py"],
    });
  });
});
