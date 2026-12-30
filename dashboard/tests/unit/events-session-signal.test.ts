import { describe, it, expect } from "vitest";
import { defaultBadge, EVENT_TYPE_GROUPS, getBadge, getEventDetail, getSummaryRows } from "@/lib/events";
import type { AgentEvent } from "@/lib/types";

// session_signal rendering at the pure-function layer: the feed line
// names the signal, the summary rows list its metadata.

function signal(name: string | undefined, data?: Record<string, string | number | boolean | null>): AgentEvent {
  return {
    id: "evt-1",
    session_id: "00000000-0000-0000-0000-000000000001",
    flavor: "claude-code",
    event_type: "session_signal",
    model: null,
    tokens_input: null,
    tokens_output: null,
    tokens_total: null,
    latency_ms: null,
    tool_name: null,
    has_content: false,
    occurred_at: "2026-10-30T10:00:00Z",
    payload: { signal: name, signal_data: data },
  } as AgentEvent;
}

describe("session_signal", () => {
  it("has its own badge and sits in the Run filter group", () => {
    expect(getBadge("session_signal").label).toBe("SIGNAL");
    expect(EVENT_TYPE_GROUPS.Run).toContain("session_signal");
  });

  it("names each known signal in the feed line", () => {
    expect(getEventDetail(signal("context_compaction_started", { trigger: "manual" }))).toBe(
      "compaction started · manual",
    );
    expect(getEventDetail(signal("context_compacted", { trigger: "auto" }))).toBe("context compacted · auto");
    expect(getEventDetail(signal("context_compacted"))).toBe("context compacted");
    expect(
      getEventDetail(
        signal("model_switched", { from_model: "claude-sonnet-5", to_model: "claude-opus-5", source: "command" }),
      ),
    ).toBe("model claude-sonnet-5 → claude-opus-5 · command");
  });

  it("shows an unknown signal by name and survives a missing one", () => {
    expect(getEventDetail(signal("worktree_created"))).toBe("worktree created");
    expect(getEventDetail(signal(undefined))).toBe("session signal");
  });

  it("lists the metadata with labels and formats", () => {
    const rows = getSummaryRows(
      signal("model_switched", {
        from_model: "claude-sonnet-5",
        to_model: "claude-opus-5",
        requested_model: null,
        source: "auto",
        context_tokens: 182340,
        prompt_cache_warm: true,
        cache_ttl: "5m",
        estimated_cache_write_usd: 1.1396,
        pricing: "catalog",
        brand_new_key: "x",
      }),
    );
    expect(rows).toEqual([
      ["Signal", "model switched"],
      ["From model", "claude-sonnet-5"],
      ["To model", "claude-opus-5"],
      ["Requested", "—"],
      ["Source", "auto"],
      ["Context tokens", (182340).toLocaleString()],
      ["Prompt cache warm", "yes"],
      ["Cache TTL", "5m"],
      ["Est. cache write", "$1.1396"],
      ["Pricing", "catalog"],
      ["brand_new_key", "x"],
    ]);
  });

  it("prints the number of a key that is also a member of every object", () => {
    const rows = getSummaryRows(signal("brand_new_signal", { constructor: 5, valueOf: 1200 } as never));
    expect(rows.slice(1)).toEqual([
      ["constructor", "5"],
      ["valueOf", (1200).toLocaleString()],
    ]);
  });

  it.each(["__proto__", "constructor", "toString", "hasOwnProperty"])(
    "reads %s, a name every object has, as any other unknown name",
    (name) => {
      const words = name.replace(/_/g, " ");
      // Parsed, as the API's answer is: a literal's `__proto__` is not a key.
      expect(getSummaryRows(signal("brand_new_signal", JSON.parse(`{"${name}":"x"}`)))).toEqual([
        ["Signal", "brand new signal"],
        [name, "x"],
      ]);
      expect(getSummaryRows(signal("turn_ended", { cost_source: name }))).toContainEqual(["Cost source", name]);
      expect(getEventDetail(signal("turn_ended", { outcome: "interrupted", interrupted_by: name }))).toBe(
        `turn interrupted · by ${words}`,
      );
      expect(getEventDetail(signal("elicitation_responded", { action: name }))).toBe("MCP input answered");
      expect(getBadge(name)).toBe(defaultBadge);

      const call = { ...signal(undefined), event_type: "post_call", billing_mode: name, cost_reported: 1, cost_source: name };
      const rows = getSummaryRows(call as never);
      expect(rows).toContainEqual(["Billing", name]);
      expect(rows).toContainEqual(["Reported cost", `$1.00 · ${name}`]);
    },
  );

  it("names notifications and permission signals in the feed line", () => {
    expect(getEventDetail(signal("notification", { notification_type: "idle_prompt" }))).toBe(
      "notification · idle prompt",
    );
    expect(getEventDetail(signal("permission_requested", { tool_name: "Bash", command: "rm -rf node_modules" }))).toBe(
      "permission requested · Bash",
    );
    expect(
      getEventDetail(
        signal("permission_denied", { tool_name: "Bash", reason: "[Irreversible Local Destruction]" }),
      ),
    ).toBe("permission denied · Bash · [Irreversible Local Destruction]");
  });

  it("names commands, tasks, directory and settings changes in the feed line", () => {
    expect(getEventDetail(signal("command_expanded", { expansion_type: "slash_command", command_name: "review" }))).toBe(
      "command · /review",
    );
    expect(getEventDetail(signal("command_expanded", { expansion_type: "slash_command", command_name: "/review" }))).toBe(
      "command · /review",
    );
    expect(
      getEventDetail(signal("command_expanded", { expansion_type: "mcp_prompt", command_name: "mcp__docs__summarise" })),
    ).toBe("MCP prompt · /mcp__docs__summarise");
    expect(getEventDetail(signal("command_expanded"))).toBe("command");
    expect(getEventDetail(signal("task_created", { task_id: "3" }))).toBe("task created");
    expect(getEventDetail(signal("task_completed", { task_id: "3", teammate_name: "tester" }))).toBe(
      "task completed · tester",
    );
    expect(getEventDetail(signal("teammate_idle", { teammate_name: "reviewer" }))).toBe("teammate idle · reviewer");
    expect(getEventDetail(signal("teammate_idle"))).toBe("teammate idle");
    expect(getEventDetail(signal("cwd_changed", { old_cwd: "/repo", new_cwd: "/repo/api" }))).toBe("cwd → /repo/api");
    expect(getEventDetail(signal("cwd_changed"))).toBe("cwd changed");
    expect(getEventDetail(signal("config_changed", { source: "project_settings" }))).toBe(
      "settings changed · project settings",
    );
    expect(getEventDetail(signal("config_changed"))).toBe("settings changed");
  });

  it("names an MCP server's request for input and the user's response", () => {
    expect(getEventDetail(signal("elicitation_requested", { mcp_server: "asker", mode: "form" }))).toBe(
      "MCP input requested · asker",
    );
    expect(getEventDetail(signal("elicitation_responded", { mcp_server: "asker", action: "accept" }))).toBe(
      "MCP input submitted · asker",
    );
    expect(getEventDetail(signal("elicitation_responded", { mcp_server: "asker", action: "decline" }))).toBe(
      "MCP input declined · asker",
    );
    expect(getEventDetail(signal("elicitation_responded", { action: "cancel" }))).toBe("MCP input cancelled");
    expect(getEventDetail(signal("elicitation_responded", { action: "other" }))).toBe("MCP input answered");
    expect(
      getSummaryRows(signal("elicitation_responded", { mcp_server: "asker", mode: "url", elicitation_id: "el-1", action: "accept" })),
    ).toEqual([
      ["Signal", "elicitation responded"],
      ["MCP server", "asker"],
      ["Mode", "url"],
      ["Elicitation id", "el-1"],
      ["Response", "accept"],
    ]);
  });

  it("labels the command, task and directory metadata", () => {
    expect(
      getSummaryRows(signal("command_expanded", { expansion_type: "slash_command", command_name: "review", command_source: "plugin" })),
    ).toEqual([
      ["Signal", "command expanded"],
      ["Expansion", "slash_command"],
      ["Command name", "review"],
      ["Command source", "plugin"],
    ]);
    expect(getSummaryRows(signal("task_created", { task_id: "3", teammate_name: "tester" }))).toEqual([
      ["Signal", "task created"],
      ["Task id", "3"],
      ["Teammate", "tester"],
    ]);
    expect(getSummaryRows(signal("cwd_changed", { old_cwd: "/repo", new_cwd: "/repo/api" }))).toEqual([
      ["Signal", "cwd changed"],
      ["From directory", "/repo"],
      ["To directory", "/repo/api"],
    ]);
  });

  it("labels the permission metadata", () => {
    expect(
      getSummaryRows(
        signal("permission_denied", {
          tool_name: "mcp__github__create_issue",
          mcp_server: "github",
          tool_use_id: "toolu_1",
          reason: "[Data Exfiltration]",
          command: "x",
        }),
      ),
    ).toEqual([
      ["Signal", "permission denied"],
      ["Tool", "mcp__github__create_issue"],
      ["MCP server", "github"],
      ["Tool use id", "toolu_1"],
      ["Reason", "[Data Exfiltration]"],
      ["Command", "x"],
    ]);
  });
});

describe("turn_ended, skill_command_requested and directory_added", () => {
  const interrupted = (data: Record<string, string>) =>
    getEventDetail(signal("turn_ended", { outcome: "interrupted", ...data }));

  it("says who interrupted a turn", () => {
    expect(interrupted({ interrupted_by: "user", reason: "stop", via: "terminal" })).toBe("turn interrupted · by user");
    expect(interrupted({ interrupted_by: "session", reason: "stop" })).toBe("turn interrupted · by another session");
    expect(interrupted({ interrupted_by: "system", reason: "stop" })).toBe("turn interrupted · by a hook or service");
    expect(interrupted({ interrupted_by: "remote_peer" })).toBe("turn interrupted · by remote peer");
    expect(interrupted({})).toBe("turn interrupted");
  });

  it("adds the reason when it says more than a stop", () => {
    expect(interrupted({ interrupted_by: "user", reason: "permission_denied" })).toBe(
      "turn interrupted · by user · permission denied",
    );
    expect(interrupted({ interrupted_by: "user", reason: "rewind" })).toBe("turn interrupted · by user · rewind");
    expect(interrupted({ reason: "rewind" })).toBe("turn interrupted · rewind");
    expect(interrupted({ interrupted_by: "user", reason: "other" })).toBe("turn interrupted · by user");
    expect(interrupted({ interrupted_by: "user", reason: "budget_reached" })).toBe(
      "turn interrupted · by user · budget reached",
    );
  });

  it("shows any other outcome in the source's own words", () => {
    expect(getEventDetail(signal("turn_ended", { outcome: "error_max_turns" }))).toBe("turn ended · error_max_turns");
    expect(getEventDetail(signal("turn_ended", { outcome: "completed", interrupted_by: "user" }))).toBe(
      "turn ended · completed",
    );
    expect(getEventDetail(signal("turn_ended"))).toBe("turn ended");
  });

  it("gives what the turn took: its time, its model turns and its reported cost", () => {
    const ended = (data: Record<string, string | number | boolean | null>) =>
      getEventDetail(signal("turn_ended", { outcome: "success", is_error: false, ...data }));
    expect(ended({ duration_ms: 12_430, model_turns: 3, cost_reported: 0.0123 })).toBe(
      "turn ended · 12.4s · 3 model turns · $0.012 reported",
    );
    // A subscription's turn has no cost.
    expect(ended({ duration_ms: 869, model_turns: 1 })).toBe("turn ended · 869ms · 1 model turn");
    // A turn that only compacted the conversation ran no model turn.
    expect(ended({ duration_ms: 4217, model_turns: 0, cost_reported: 0.00078573 })).toBe(
      "turn ended · 4.2s · <$0.001 reported",
    );
    expect(ended({ duration_ms: 185_400 })).toBe("turn ended · 3m 5s");
    expect(ended({ duration_ms: 119_700 })).toBe("turn ended · 2m 0s");
    // Never sixty seconds: what rounds to them is a minute.
    expect(ended({ duration_ms: 59_949 })).toBe("turn ended · 59.9s");
    expect(ended({ duration_ms: 59_950 })).toBe("turn ended · 1m 0s");
    expect(ended({ duration_ms: 7_980_000 })).toBe("turn ended · 2h 13m");
    expect(ended({})).toBe("turn ended");
  });

  it("leads with how a turn went when it did not go well", () => {
    const took = { duration_ms: 65_000, model_turns: 20 };
    expect(getEventDetail(signal("turn_ended", { outcome: "error_max_turns", is_error: true, ...took }))).toBe(
      "turn ended · error_max_turns · 1m 5s · 20 model turns",
    );
    // The SDK says success of a turn that ended on an API failure too.
    expect(getEventDetail(signal("turn_ended", { outcome: "success", is_error: true, ...took }))).toBe(
      "turn ended · failed · 1m 5s · 20 model turns",
    );
    expect(getEventDetail(signal("turn_ended", { is_error: true }))).toBe("turn ended · failed");
    expect(interrupted({ interrupted_by: "user" })).toBe("turn interrupted · by user");
    expect(
      getEventDetail(signal("turn_ended", { outcome: "interrupted", is_error: true, ...took, cost_reported: 0.25 })),
    ).toBe("turn interrupted · 1m 5s · 20 model turns · $0.250 reported");
  });

  it("names a skill's shell command and an added directory", () => {
    expect(getEventDetail(signal("skill_command_requested", { command_name: "pr-summary", tool_name: "Bash" }))).toBe(
      "skill command · /pr-summary · Bash",
    );
    expect(getEventDetail(signal("skill_command_requested", { command_name: "/pr-summary" }))).toBe(
      "skill command · /pr-summary",
    );
    expect(getEventDetail(signal("skill_command_requested", { tool_name: "Bash" }))).toBe("skill command · Bash");
    expect(getEventDetail(signal("skill_command_requested"))).toBe("skill command");
    expect(getEventDetail(signal("directory_added", { directory: "/work/other-repo" }))).toBe(
      "directory added · /work/other-repo",
    );
    expect(getEventDetail(signal("directory_added"))).toBe("directory added");
  });

  it("labels their metadata", () => {
    expect(
      getSummaryRows(
        signal("turn_ended", { outcome: "interrupted", interrupted_by: "user", reason: "other", via: "client" }),
      ),
    ).toEqual([
      ["Signal", "turn ended"],
      ["Outcome", "interrupted"],
      ["Stopped by", "user"],
      ["Reason", "other"],
      ["Via", "client"],
    ]);
    // Every key the Claude Agent SDK interceptor sends.
    expect(
      getSummaryRows(
        signal("turn_ended", {
          outcome: "success",
          is_error: true,
          terminal_reason: "api_error",
          stop_reason: "stop_sequence",
          api_error_status: 404,
          model_turns: 1200,
          duration_ms: 95_000,
          duration_api_ms: 846,
          permission_denials: 2,
          trigger: "task-notification",
          cost_reported: 0.0123,
          cost_source: "agent",
          cost_basis: "list",
        }),
      ),
    ).toEqual([
      ["Signal", "turn ended"],
      ["Outcome", "success"],
      ["Failed", "yes"],
      ["Terminal reason", "api_error"],
      ["Stop reason", "stop_sequence"],
      ["HTTP status", "404"],
      ["Model turns", (1200).toLocaleString()],
      ["Duration", "1m 35s"],
      ["API time", "846ms"],
      ["Permission denials", "2"],
      ["Trigger", "task-notification"],
      ["Reported cost", "$0.012"],
      ["Cost source", "computed by the client"],
      ["Cost basis", "list"],
    ]);
    expect(
      getSummaryRows(signal("skill_command_requested", { invoked_by: "claude", command: "gh pr diff" })),
    ).toEqual([
      ["Signal", "skill command requested"],
      ["Invoked by", "claude"],
      ["Command", "gh pr diff"],
    ]);
    expect(getSummaryRows(signal("directory_added", { source: "slash_command", directory: "/work/other-repo" }))).toEqual(
      [
        ["Signal", "directory added"],
        ["Source", "slash_command"],
        ["Directory", "/work/other-repo"],
      ],
    );
  });
});

describe("agent_handoff (an OpenTelemetry GenAI hand-off)", () => {
  it("names the agent handing off and the agent it hands to", () => {
    expect(getEventDetail(signal("agent_handoff", { from: "triage_agent", to: "weather_agent" }))).toBe(
      "hand-off · triage_agent → weather_agent",
    );
  });

  it("names only what the spans gave", () => {
    expect(getEventDetail(signal("agent_handoff", { to: "weather_agent" }))).toBe("hand-off → weather_agent");
    expect(getEventDetail(signal("agent_handoff", { from: "triage_agent" }))).toBe("hand-off · triage_agent");
    expect(getEventDetail(signal("agent_handoff"))).toBe("hand-off");
  });

  it("labels its from and to in the summary rows", () => {
    expect(getSummaryRows(signal("agent_handoff", { from: "triage_agent", to: "weather_agent" }))).toEqual([
      ["Signal", "agent handoff"],
      ["From agent", "triage_agent"],
      ["To agent", "weather_agent"],
    ]);
  });
});

describe("guardrail_tripwire (a framework guardrail that fired)", () => {
  it("names the guardrail and its kind", () => {
    expect(
      getEventDetail(signal("guardrail_tripwire", { guardrail: "no_math", kind: "input", agent: "tutor" })),
    ).toBe("guardrail tripped · no_math · input");
    expect(getEventDetail(signal("guardrail_tripwire", { guardrail: "block_secrets", kind: "tool_input" }))).toBe(
      "guardrail tripped · block_secrets · tool input",
    );
  });

  it("names only what the sensor gave", () => {
    expect(getEventDetail(signal("guardrail_tripwire", { kind: "output" }))).toBe("guardrail tripped · output");
    expect(getEventDetail(signal("guardrail_tripwire", { guardrail: "tone" }))).toBe("guardrail tripped · tone");
    expect(getEventDetail(signal("guardrail_tripwire"))).toBe("guardrail tripped");
  });

  it("labels its guardrail, kind and agent in the summary rows", () => {
    expect(
      getSummaryRows(signal("guardrail_tripwire", { guardrail: "no_math", kind: "input", agent: "tutor" })),
    ).toEqual([
      ["Signal", "guardrail tripwire"],
      ["Guardrail", "no_math"],
      ["Kind", "input"],
      ["Agent", "tutor"],
    ]);
  });

  it("reads a tool guardrail's kind as words in the summary rows", () => {
    expect(
      getSummaryRows(signal("guardrail_tripwire", { guardrail: "block_secrets", kind: "tool_input", agent: "reader" })),
    ).toEqual([
      ["Signal", "guardrail tripwire"],
      ["Guardrail", "block_secrets"],
      ["Kind", "tool input"],
      ["Agent", "reader"],
    ]);
  });
});
