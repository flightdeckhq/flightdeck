import { describe, it, expect } from "vitest";
import { endedInterrupted, getEventDetail, getSummaryRows, runStateLabel } from "@/lib/events";
import type { AgentEvent, EventPayloadFields } from "@/lib/types";

// A run that someone cut off: its session_end carries
// end_reason=interrupted, from the Claude Code plugin.

function event(eventType: string, occurredAt: string, payload?: EventPayloadFields): AgentEvent {
  return {
    id: `${eventType}-${occurredAt}`,
    session_id: "00000000-0000-0000-0000-000000000001",
    flavor: "claude-code",
    event_type: eventType,
    model: null,
    tokens_input: null,
    tokens_output: null,
    tokens_total: null,
    latency_ms: null,
    tool_name: null,
    has_content: false,
    occurred_at: occurredAt,
    payload,
  } as AgentEvent;
}
const end = (occurredAt: string, payload?: EventPayloadFields) => event("session_end", occurredAt, payload);

const T1 = "2026-12-20T10:00:00Z";
const T2 = "2026-12-20T10:05:00Z";

describe("a session_end's end_reason", () => {
  it("is in the feed line only when the run was interrupted", () => {
    expect(getEventDetail(end(T1, { end_reason: "interrupted" }))).toBe("run ended · interrupted");
    expect(getEventDetail(end(T1, { end_reason: "prompt_input_exit", close_reason: "normal_exit" }))).toBe("run ended");
    expect(getEventDetail(end(T1))).toBe("run ended");
  });

  it("gives way to a close reason that says more than a normal exit", () => {
    expect(getEventDetail(end(T1, { end_reason: "interrupted", close_reason: "directive_shutdown" }))).toBe(
      "run ended · directive_shutdown",
    );
    expect(getEventDetail(end(T1, { end_reason: "interrupted", close_reason: "normal_exit" }))).toBe(
      "run ended · interrupted",
    );
  });

  it("is listed in the end's details, whatever it is", () => {
    expect(getSummaryRows(end(T1, { end_reason: "logout" }))).toEqual([
      ["Event", "run ended"],
      ["End reason", "logout"],
    ]);
    expect(getSummaryRows(end(T1))).toEqual([["Event", "run ended"]]);
  });
});

describe("endedInterrupted", () => {
  it("reads the latest end, in any order of the events", () => {
    const cutOff = end(T1, { end_reason: "interrupted" });
    const finished = end(T2);
    expect(endedInterrupted([cutOff])).toBe(true);
    expect(endedInterrupted([cutOff, finished])).toBe(false);
    expect(endedInterrupted([finished, cutOff])).toBe(false);
    expect(endedInterrupted([end(T1), end(T2, { end_reason: "interrupted" })])).toBe(true);
  });

  it("needs an end", () => {
    expect(endedInterrupted([])).toBe(false);
    expect(endedInterrupted([event("tool_call", T1)])).toBe(false);
  });
});

describe("runStateLabel", () => {
  it("adds the interrupt to a closed run only", () => {
    expect(runStateLabel("closed", true)).toBe("closed · interrupted");
    expect(runStateLabel("closed", false)).toBe("closed");
    // Resumed since: its last end is an old one.
    expect(runStateLabel("active", true)).toBe("active");
  });
});
