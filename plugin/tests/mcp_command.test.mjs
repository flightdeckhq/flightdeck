// contracts/mcp_command_vectors.json holds the cases of the rule that finds the
// credentials in an MCP server's command line. The sensor
// (sensor/tests/unit/test_mcp_command.py) and the Go package (api/mcpidentity)
// pass the same ones.

import "./clean_env.mjs";
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { readCommand } from "../hooks/scripts/mcp_command.mjs";
import { matchForm, replacedForm, shownForm } from "../hooks/scripts/mcp_identity.mjs";

const DOC = JSON.parse(
  readFileSync(new URL("../../contracts/mcp_command_vectors.json", import.meta.url), "utf8"),
);
// What a case repeats is written out.
for (const vec of [...DOC.vectors, ...DOC.unread]) {
  const whole = (text) =>
    Object.entries(vec.times ?? {}).reduce((all, [sign, [part, times]]) => all.replaceAll(sign, part.repeat(times)), text);
  for (const key of ["text", "shown", "replaced"]) if (vec[key]) vec[key] = whole(vec[key]);
  vec.args &&= vec.args.map(whole);
}
const given = (vec) => vec.text ?? vec.args;

describe("contracts/mcp_command_vectors.json", () => {
  for (const vec of DOC.vectors) {
    it(vec.id, () => {
      for (const [references, wanted] of [[true, vec.shown], [false, vec.replaced ?? vec.shown]]) {
        const { line, read } = readCommand(given(vec), { references });
        assert.equal(line, wanted);
        assert.ok(read);
        if (line === null) continue;
        assert.ok(!line.includes(DOC.secret));
        assert.deepEqual(readCommand(line, { references }), { line: null, read: true }, "read once more");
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
    it(`not found: ${vec.id}`, () =>
      assert.deepEqual(readCommand(given(vec), { references: true }), { line: null, read: true }));
  }

  for (const vec of [...DOC.unread, ...DOC.unread_arguments]) {
    it(`unread: ${vec.id}`, () => {
      for (const references of [true, false]) {
        assert.deepEqual(readCommand(given(vec), { references }), { line: vec.shown, read: false });
      }
      const shown = shownForm(given(vec), "command", "srv");
      assert.equal(shown, `stdio://${vec.shown}`);
      assert.equal(shownForm(shown, "entry", "srv"), shown);
      assert.equal(replacedForm(given(vec), {}), null, "no entry is compared with it");
      const line = [given(vec)].flat().join(" ").trim().replace(/\s+/g, " ");
      assert.equal(matchForm(given(vec), "command", {}), `stdio://${line}`);
    });
  }

  for (const [name, equal] of [["same", true], ["apart", false]]) {
    for (const vec of DOC[name]) {
      it(`${name}: ${vec.id}`, () => {
        const [one, other] = vec.commands.map((text) => shownForm(text, "command", "srv"));
        assert.equal(one === other, equal, `${one} and ${other}`);
        if (equal) return;
        const [first, second] = vec.commands.map((text) => replacedForm(text, {}));
        assert.ok(first === null || first !== second, `${first} and ${second}`);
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

it("a command is shown without its arguments when the rule fails", () => {
  const command = ["npx", "srv", "--token", "sk-SECRET"];
  const { reverse } = Array.prototype;
  let read, shown, replaced;
  try {
    Array.prototype.reverse = () => {
      throw new RangeError("Maximum call stack size exceeded");
    };
    read = readCommand(command, { references: true });
    shown = shownForm(command, "command", "srv");
    replaced = replacedForm(command, {});
  } finally {
    Array.prototype.reverse = reverse;
  }
  assert.deepEqual(read, { line: "npx <redacted>", read: false });
  assert.equal(shown, "stdio://npx <redacted>");
  assert.equal(replaced, null);
});

// Also when its references stand for less: it is not expanded to see that.
it("a command that is too long as given has no replaced form", () => {
  const long = `\${DIR:-${"a".repeat(8192)}}`;
  assert.equal(replacedForm(["srv", "--token", "sk-SECRET", long], { DIR: "/srv" }), null);
  assert.notEqual(replacedForm(["srv", "--token", "sk-SECRET", "${DIR}"], { DIR: "/srv" }), null);
  assert.equal(replacedForm(["srv", "--token", "sk-SECRET", "${DIR}"], { DIR: long }), null);
});

// An entry is for every server with the same address, so an argument that is
// left out of one must not name another host or be another option.
it("nothing that says where a command connects is replaced", () => {
  let state = 7;
  const pick = (from) => {
    // A Lehmer generator: the same commands in every run.
    state = (state * 48271) % 0x7fffffff;
    return from[state % from.length];
  };
  const hosts = ["h.example", "evil.example", "[::1]"];
  const values = ["sk-SECRET", "a@b", "a/b", "c:d", "a b", "p;q&r", "$(run)", "Bearer", "Token", ""];
  const options = ["-url=https://o.example/mcp", "-skip-verify", "--port", "--debug=1", "-p", "-H"];
  const names = ["--token", "--auth", "-password", "--name", "API_KEY", "--header"];
  const url = () =>
    pick(["https", "http", "wss", "postgres", "x"])
    + pick(["://", "://", "://", ":", ":/", ":\\\\", "://\\", ":///"])
    + pick(["", "", `${pick(values)}@`, `${pick(values)}:${pick(values)}@`, `${pick(values)}@${pick(values)}@`])
    + pick(hosts)
    + pick(["", "", ":80", ":8_0", ":x"])
    + pick(["", "/mcp", "\\", `\\${pick(values)}`, `/${pick(values)}`])
    + pick(["", "", `@${pick(hosts)}`])
    + pick(["", "?k=", "?k=1&", "#"])
    + pick(values);
  const some = [
    () => [pick(names)],
    () => [`${pick(names)}=${pick([...values, url()])}`],
    () => [pick(["--header", "-H"]), pick(["X-Key:", "Authorization: ", "https:"]) + pick(values)],
    () => [pick(["Bearer", "Basic", "-c", "/c"])],
    () => [pick(values)],
    () => [url()],
    () => [url()],
    () => [pick(options)],
    () => [`srv ${pick(names)} ${pick(values)} ${url()}`],
  ];
  const hostOf = (argument) => {
    const { hostname = "" } = URL.canParse(argument) ? new URL(argument) : {};
    // As a parser writes an address, which is not how it was given.
    return /^(?:0\.0\.0\.\d+)$|%/.test(hostname) ? "" : hostname.toLowerCase();
  };
  let count = 0;
  for (let n = 0; n < 4000; n++) {
    const command = ["srv"];
    for (let more = pick([1, 2, 3, 4, 5]); more > 0; more--) command.push(...pick(some)());
    const { line, read } = readCommand(command, { references: false });
    if (!read) {
      assert.equal(line, "srv <redacted>");
      continue;
    }
    count++;
    const form = line ?? command.join(" ");
    for (const argument of command) {
      assert.ok(form.toLowerCase().includes(hostOf(argument)), `${JSON.stringify(command)}: ${form}`);
      if (options.includes(argument)) assert.ok(form.split(" ").includes(argument), `${JSON.stringify(command)}: ${form}`);
    }
    assert.deepEqual(readCommand(form, { references: false }), { line: null, read: true }, form);
  }
  assert.ok(count > 3000, count);
});

describe("how long the rule takes", () => {
  // At best: the machine does other things too.
  const milliseconds = (text) => {
    const times = [];
    for (let n = 0; n < 3; n++) {
      const started = performance.now();
      readCommand(text, { references: true });
      times.push(performance.now() - started);
    }
    return Math.min(...times);
  };

  // A hook waits for it. Without the limits some of these took seconds.
  for (const text of ["a", "a ", "a:", "a=", "${A}", "${A:-", '"a ', "--token ", "--token a ", "bearer a ", "-aB ", "-c ", "x://", "x://a:b ", "x://a?b ", "x://a\\@", "$(a ", "'a ", "a=b "]) {
    it(`the longest command of ${text}`, () => {
      const longest = `--token x ${text.repeat((8192 - 30) / text.length)}'"'a'"'`;
      assert.ok(milliseconds(longest) < 500);
    });
  }

  for (const text of ["\" ' ", "a=", "${A:-", "'\""]) {
    it(`a command past the limits of ${text}`, () => {
      assert.ok(milliseconds(`srv ${text.repeat(100_000 / text.length)}`) < 500);
    });
  }
});
