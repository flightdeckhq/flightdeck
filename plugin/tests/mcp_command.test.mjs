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
        assert.equal(read, wanted !== false); // else a reference in an argument that is not read
        if (!read) continue;
        assert.equal(line, wanted);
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
      assert.equal(replaced, wanted ? matchForm(wanted, "command", {}) : null);
      if (vec.shown?.includes("<redacted>")) assert.equal(matchForm(shown, "entry", {}), replaced);
    });
  }

  for (const vec of DOC.not_found) {
    it(`not found: ${vec.id}`, () =>
      assert.deepEqual(readCommand(given(vec), { references: true }), { line: null, read: true }));
  }

  for (const vec of DOC.unread) {
    it(`unread: ${vec.id}`, () => {
      for (const references of [true, false]) {
        assert.deepEqual(readCommand(given(vec), { references }), { line: vec.shown, read: false });
      }
      // A shown form has no default of a reference, and a replaced one has it as a value.
      if (String(given(vec)).includes(":-")) return;
      assert.equal(replacedForm(given(vec), {}), null, "no entry is compared with it");
      const shown = shownForm(given(vec), "command", "srv");
      assert.equal(shown, `stdio://${vec.shown}`);
      assert.equal(shownForm(shown, "entry", "srv"), shown);
      const line = [given(vec)].flat().join(" ").trim().replace(/\s+/g, " ");
      assert.equal(matchForm(given(vec), "command", {}), `stdio://${line}`);
    });
  }

  for (const vec of DOC.same) {
    it(`same: ${vec.id}`, () => {
      const [one, other] = vec.commands.map((command) => shownForm(command, "command", "srv"));
      assert.equal(one, other);
    });
  }

  for (const vec of DOC.apart) {
    it(`apart: ${vec.id}`, () => {
      const [one, other] = vec.commands;
      assert.ok(readCommand(one, { references: true }).read);
      for (const references of [true, false]) {
        const [allowed, hostile] = [one, other].map((command) => readCommand(command, { references }));
        assert.ok(!hostile.read || allowed.line === null || allowed.line !== hostile.line, allowed.line);
      }
      assert.notEqual(matchForm(one, "command", {}), matchForm(other, "command", {}));
    });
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
  const { toReversed } = Array.prototype;
  let read, shown, replaced;
  try {
    Array.prototype.toReversed = () => {
      throw new RangeError("Maximum call stack size exceeded");
    };
    read = readCommand(command, { references: true });
    shown = shownForm(command, "command", "srv");
    replaced = replacedForm(command, {});
  } finally {
    Array.prototype.toReversed = toReversed;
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

/** Picks one of a list, the same ones in every run: a Lehmer generator. */
function picker(state) {
  return (from) => {
    state = (state * 48271) % 0x7fffffff;
    return from[state % from.length];
  };
}

// An entry is for every server with the same address, so an argument that is
// left out of one must not name another host or be another option.
it("nothing that says where a command connects is replaced", () => {
  const pick = picker(7);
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
  assert.ok(count > 1000, count);
});

const WORDS = ["one", "two", "a;b", "sk-9X/y", "{a,b}"];
const LINES = [
  "srv --port 80", "cd /srv && srv", "API_KEY=${KEY} srv", "API_KEY=${KEY}; srv", "x --token",
  "API_KEY=one srv", "API_KEY=two srv", "API_KEY=one;evil srv", "API_KEY=$(evil) srv",
  'API_KEY="a"x "evil.sh" srv', "API_KEY=one evil.sh srv", "srv --token one", "one two",
  'srv --token "a"x "https://evil.example/mcp"', "srv --token\nevil.sh", "srv --token two",
  "srv --token {a,https://evil.example/mcp}", "Bearer one", "Bearer two", "it is so",
];
const OTHERS = ["srv", "main.js", "evil.js", "--port", "-skip-verify", "Bearer", "one", "", '"--token"'];

/**
 * A command with "*" for what its address may leave out: the value of a header,
 * what is no place in a URL, and the one word of a credential.
 */
function mayBeHidden(command) {
  const shown = command.map((argument, n) => {
    const before = command[n - 1];
    // Not another option, no URL, and not the word of a scheme.
    if (before === "--token" && /^(?!-|https:|Bearer$)\S+$/.test(argument)) return "*";
    const header = before === "--header" && /^(X-[A-Z]+: ?)./.exec(argument);
    if (header) return `${header[1]}*`;
    const setting = /^(--token=|API_KEY=)(.+)$/.exec(argument);
    if (setting && WORDS.includes(setting[2])) return `${setting[1]}*`;
    const url = /^(https:\/\/)(?:.+(@))?([a-z.]+\/[a-z]*)(\?[a-z]+=)?.*$/.exec(argument);
    return url ? url[1] + (url[2] ? "*@" : "") + url[3] + (url[4] ? `${url[4]}*` : "") : argument;
  });
  return shown.join(" ").trim().replace(/\s+/g, " ");
}

// Argument for argument, as far as a text says where one ends.
it("commands with one address are equal but for what it may leave out", () => {
  const pick = picker(11);
  const some = [
    () => ["--token", pick(WORDS)],
    () => ["--token"],
    () => [pick(["--token=", "API_KEY="]) + pick(WORDS)],
    () => ["--header", pick(["X-A: ", "X-A:", "X-B: "]) + pick([...WORDS, "a b"])],
    () => [
      `https://${pick(["", "one@", "two:x@"])}${pick(["h.example/", "evil.example/", "h.example/mcp"])}`
        + pick(["", "?k=one", "?k=two", "?l=one"]),
    ],
    () => ["-c", pick(LINES)],
    () => [pick(LINES)],
    () => [pick(OTHERS)],
  ];
  const addresses = new Map();
  let alike = 0;
  for (let n = 0; n < 30_000; n++) {
    const command = ["sh"];
    for (let more = pick([1, 2, 3]); more > 0; more--) command.push(...pick(some)());
    const { line, read } = readCommand(command, { references: false });
    if (!read) continue;
    const address = (line ?? command.join(" ")).trim().replace(/\s+/g, " ");
    const first = addresses.get(address);
    if (!first) addresses.set(address, command);
    else {
      assert.equal(mayBeHidden(command), mayBeHidden(first), `${address}: ${JSON.stringify([first, command])}`);
      alike++;
    }
  }
  assert.ok(alike > 3000, alike);
});

describe("how long the rule takes", () => {
  // A hook waits for it. It takes some milliseconds; the bound has room for a
  // machine that does other things, and not for a time that grows with the square.
  for (const text of ["a", "a ", "a:", "a=", "${A}", "${A:-", '"a ', "--token ", "--token a ", "bearer a ", "-aB ", "-c ", "x://", "x://a:b ", "x://a?b ", "x://a\\@", "sh -c ", "'a ", "a=b "]) {
    it(`the longest command of ${text}`, () => {
      const longest = `--port 80 ${text.repeat((8192 - 30) / text.length)}`;
      for (const command of [longest, ["srv", longest]]) {
        const started = performance.now();
        readCommand(command, { references: true });
        assert.ok(performance.now() - started < 5000);
      }
    });
  }
});
