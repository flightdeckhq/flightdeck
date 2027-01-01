import { describe, it, expect } from "vitest";
import { type SortState, toggleSort } from "@/lib/agents-sort";

describe("toggleSort", () => {
  it("flips direction when the same column is clicked", () => {
    const next = toggleSort({ column: "tokens_7d", direction: "desc" }, "tokens_7d");
    expect(next.direction).toBe("asc");
  });

  it("resets to default direction (desc) on a different numeric column", () => {
    const next = toggleSort({ column: "tokens_7d", direction: "asc" }, "errors_7d");
    expect(next).toEqual({ column: "errors_7d", direction: "desc" });
  });

  it("resets to default direction (asc) on agent_name column", () => {
    const next = toggleSort({ column: "tokens_7d", direction: "asc" }, "agent_name");
    expect(next).toEqual({ column: "agent_name", direction: "asc" });
  });
});
