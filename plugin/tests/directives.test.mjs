// core/directives.mjs: the events a directive owes and the sentence a stop
// refuses with, against contracts/directive_events.json, which any other
// implementation asserts too.

import "./clean_env.mjs";
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { CLAUDE_CODE_WORDS, eventsForDirective as claudeCodeEvents, stopMessage } from "../hooks/scripts/claude_code/control.mjs";
import { eventsForDirective, stopRefusal } from "../hooks/scripts/core/directives.mjs";
import { buildToolErrorBlock } from "../hooks/scripts/core/tool_content.mjs";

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

describe("the events a directive owes", () => {
  for (const { name, agent, directive, events } of CONTRACT.cases) {
    it(`${agent}: ${name}`, () => {
      const { base, words } = CONTRACT.agents[agent];
      assert.equal(bytes(eventsForDirective(directive, base, words)), JSON.stringify(events, null, 2));
    });
  }
});

describe("Claude Code's directive events", () => {
  it("are built from the words the contract holds", () => {
    assert.deepEqual(CLAUDE_CODE_WORDS, CONTRACT.agents.claude_code.words);
  });
  for (const { name, directive, events } of CONTRACT.cases.filter((c) => c.agent === "claude_code")) {
    it(name, () => {
      assert.equal(bytes(claudeCodeEvents(directive, CONTRACT.agents.claude_code.base)), JSON.stringify(events, null, 2));
    });
  }
});

describe("another agent", () => {
  it("is never called Claude Code", () => {
    const { base, words } = CONTRACT.agents.opencode;
    const said = [
      ...CONTRACT.cases
        .filter(({ agent }) => agent !== "claude_code")
        .map(({ agent, directive }) => eventsForDirective(directive, base, CONTRACT.agents[agent].words)),
      stopRefusal("manual stop", words),
      buildToolErrorBlock({}, true, words.name),
    ];
    assert.doesNotMatch(JSON.stringify(said), /claude/i);
    assert.match(JSON.stringify(said), /tool failed \(OpenCode reported no error detail\)/);
  });
});

describe("the sentence a stop refuses with", () => {
  for (const { agent, reason, text } of CONTRACT.refusals) {
    it(`${agent}: ${reason}`, () => {
      assert.equal(stopRefusal(reason, CONTRACT.agents[agent].words), text);
      assert.ok(text.startsWith("Flightdeck: "));
    });
  }

  it("is Claude Code's own for Claude Code", () => {
    assert.equal(stopMessage("manual stop"), "Stopped by Flightdeck: an operator stopped this session.");
    assert.equal(stopMessage("token_budget_exceeded"), "Stopped by Flightdeck: this session reached its token budget.");
  });
});
