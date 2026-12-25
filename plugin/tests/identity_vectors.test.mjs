// The plugin reproduces contracts/identity_vectors.json, the identity
// derivation vectors generated from the Python sensor. The Go ingestion
// port (ingestion/identity) asserts the same file, so the three
// implementations cannot drift apart unnoticed.

import "./clean_env.mjs";
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { NAMESPACE_FLIGHTDECK, deriveAgentId, trimRole } from "../hooks/scripts/agent_id.mjs";
import { uuid5 } from "../hooks/scripts/uuid5.mjs";

const readContract = (name) =>
  JSON.parse(readFileSync(new URL(`../../contracts/${name}`, import.meta.url), "utf8"));
const vectors = readContract("identity_vectors.json");

describe("contracts/identity_vectors.json", () => {
  it("names the plugin's namespace", () => {
    assert.equal(vectors.namespace_flightdeck, NAMESPACE_FLIGHTDECK);
  });

  it("uuid5 reproduces every vector", () => {
    assert.ok(vectors.uuid5.length > 0);
    for (const v of vectors.uuid5) {
      assert.equal(uuid5(v.namespace, v.name), v.uuid, v.name);
    }
  });

  // Claude Code keeps names of its own (ARCHITECTURE.md, Identity model).
  const codingAgents = readContract("client_types.json").client_types.filter(
    (c) => c.agent_type === "coding" && c.id !== "claude_code",
  );
  assert.ok(codingAgents.length > 0);
  for (const { id } of codingAgents) {
    it(`uuid5 reproduces a session, a sub-agent and an event of ${id}`, () => {
      const prefix = `flightdeck://${id.replaceAll("_", "-")}`;
      const named = (start) => vectors.uuid5.filter((v) => v.name.startsWith(start));
      const sessions = named(`${prefix}/session/`);
      assert.equal(sessions.length, 2, "a session and a sub-agent");
      const session = sessions[0].name.slice(`${prefix}/session/`.length);
      const events = named(`${prefix}/event/${session}/`);
      assert.equal(events.length, 1, "an event of that session");
      for (const v of [...sessions, ...events]) {
        assert.equal(uuid5(NAMESPACE_FLIGHTDECK, v.name), v.uuid, v.name);
      }
    });
  }

  it("trimRole removes exactly what the sensor's str.strip() removes", () => {
    const want = new Set(vectors.role_trim_code_points);
    assert.ok(want.size > 0);
    for (let cp = 0; cp <= 0x10ffff; cp++) {
      if (cp >= 0xd800 && cp <= 0xdfff) continue;
      const trimmed = trimRole(`a${String.fromCodePoint(cp)}`) === "a";
      assert.equal(trimmed, want.has(cp), `U+${cp.toString(16).padStart(4, "0")}`);
    }
  });

  it("deriveAgentId reproduces every vector", () => {
    assert.ok(vectors.agent_id.length > 0);
    for (const v of vectors.agent_id) {
      const { agent_id: want, ...input } = v;
      assert.equal(deriveAgentId(input), want, JSON.stringify(input));
    }
  });
});
