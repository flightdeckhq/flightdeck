// contracts/mcp_command_vectors.json holds the cases of the rule that finds the
// credentials in an MCP server's command line. The sensor
// (sensor/tests/unit/test_mcp_command.py) and the Go package (api/mcpidentity)
// pass the same ones.

import "./clean_env.mjs";
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { withoutCredentials } from "../hooks/scripts/mcp_command.mjs";
import { matchForm, replacedForm, shownForm } from "../hooks/scripts/mcp_identity.mjs";

const DOC = JSON.parse(
  readFileSync(new URL("../../contracts/mcp_command_vectors.json", import.meta.url), "utf8"),
);
const given = (vec) => vec.text ?? vec.args;

describe("contracts/mcp_command_vectors.json", () => {
  for (const vec of DOC.vectors) {
    it(vec.id, () => {
      for (const [references, wanted] of [[true, vec.shown], [false, vec.replaced ?? vec.shown]]) {
        const line = withoutCredentials(given(vec), { references });
        assert.equal(line, wanted);
        if (line === null) continue;
        assert.ok(!line.includes(DOC.secret));
        assert.equal(withoutCredentials(line, { references }), null, "read once more");
      }
      // In the shown form a default is left out before the rule is applied.
      if (String(given(vec)).includes(":-")) return;
      // The shown form is the address of an event, and an entry that is typed
      // as an event shows the address is for the same server.
      const shown = shownForm(given(vec), "command", "srv");
      assert.equal(shown, matchForm(vec.shown ?? given(vec), "command", {}));
      assert.equal(shownForm(shown, "entry", "srv"), shown);
      const replaced = replacedForm(given(vec), {});
      const wanted = vec.replaced ?? vec.shown;
      assert.equal(replaced, wanted && matchForm(wanted, "command", {}));
      if (vec.shown?.includes("<redacted>")) assert.equal(matchForm(shown, "entry", {}), replaced);
    });
  }

  for (const vec of DOC.not_found) {
    it(`not found: ${vec.id}`, () => assert.equal(withoutCredentials(given(vec), { references: true }), null));
  }

  for (const [name, equal] of [["same", true], ["apart", false]]) {
    for (const vec of DOC[name]) {
      it(`${name}: ${vec.id}`, () => {
        const [one, other] = vec.commands.map((text) => shownForm(text, "command", "srv"));
        assert.equal(one === other, equal, `${one} and ${other}`);
      });
    }
  }
});

it("the value of a variable is replaced in the replaced form only", () => {
  const command = ["srv", "--header", "Authorization:${AUTH}", "--token", "${TOKEN:-sk-SECRET}", "--dir", "${DIR:-/srv}"];
  const env = { AUTH: "Bearer sk-SECRET", DIR: "/data" };
  assert.equal(
    shownForm(command, "command", "srv", env),
    "stdio://srv --header Authorization:${AUTH} --token ${TOKEN} --dir ${DIR}",
  );
  assert.equal(
    replacedForm(command, env),
    "stdio://srv --header Authorization:<redacted> --token <redacted> --dir /data",
  );
});

it("a long command is read in one go", () => {
  // The time grows with the length, not with its square: twelve times this much
  // text would take minutes.
  for (const text of ["a", "a:", "${A}", '"a ', 'a="', "--token ", "bearer ", "x://", "x://a:b", "x://a?b&", "- ", "'a "]) {
    const started = performance.now();
    withoutCredentials(text.repeat(100_000 / text.length), { references: true });
    assert.ok(performance.now() - started < 20_000, text);
  }
});
