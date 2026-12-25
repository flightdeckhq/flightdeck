// core/directives.mjs: the events a directive owes and the sentence a stop
// refuses with, against contracts/directive_events.json, which any other
// implementation asserts too.

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { eventsForDirective, stopMessage } from "../hooks/scripts/claude_code/control.mjs";

const CONTRACT = JSON.parse(readFileSync(new URL("../../contracts/directive_events.json", import.meta.url), "utf8"));

/** The bytes of ``events`` as they are sent, with ``<now>`` for the time they were built. */
function bytes(events) {
  return JSON.stringify(
    events.map((event) => {
      assert.ok(Math.abs(Date.now() - Date.parse(event.timestamp)) < 60_000, event.timestamp);
      return { ...event, timestamp: "<now>" };
    }),
    null,
    2,
  );
}

describe("Claude Code's directive events", () => {
  for (const { name, directive, events } of CONTRACT.cases.filter((c) => c.agent === "claude_code")) {
    it(name, () => {
      assert.equal(bytes(eventsForDirective(directive, CONTRACT.agents.claude_code.base)), JSON.stringify(events, null, 2));
    });
  }
});

describe("the sentence a stop refuses with", () => {
  it("is Claude Code's own for Claude Code", () => {
    assert.equal(stopMessage("manual stop"), "Stopped by Flightdeck: an operator stopped this session.");
    assert.equal(stopMessage("token_budget_exceeded"), "Stopped by Flightdeck: this session reached its token budget.");
  });
});
