// The address of an MCP server the OpenCode plugin sends: it holds no value of
// a variable, wherever OpenCode has filled one in (ARCHITECTURE.md, Plugin
// (OpenCode) > MCP servers). Every planted value holds the word "planted", in
// each of its parts, and no name of a variable does. Text of a query holds it
// too: no query is sent, whoever wrote it.
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { changed, ofType, report, reportServer, setEnv } from "./opencode_report.mjs";

const server = reportServer();
const PLANTED = /planted/i;

/** Every text in `value`, keys too. JSON would write some characters in another way. */
function texts(value) {
  if (typeof value === "string") return [value];
  return value && typeof value === "object" ? Object.entries(value).flat().flatMap(texts) : [];
}

/**
 * Replay a session whose settings hold these servers, each [name, address]: a
 * URL, or a command and its arguments. Returns its events.
 */
async function sentWith(t, servers) {
  const recording = changed("2.6.7/mcp-direct", (r) => {
    if (r.name === "mcp.transform") {
      r.data.result = servers.map(([name, address]) => [
        name,
        Array.isArray(address) ? { type: "local", command: address } : { type: "remote", url: address },
      ]);
    }
  });
  const { events, box } = await report(t, server, recording);
  assert.equal(box.log(), "");
  return events;
}

describe("a server's address holds no value of a variable", () => {
  // `{V}` is where OpenCode has filled in `value`, the value of the variable `name`.
  const rows = [
    ["with an escape in small letters", "PROBE_TOKEN", "planted%2fplanted%2b", "https://example.com/{V}/mcp", "https://example.com/${PROBE_TOKEN}/mcp"],
    ["with an escape of a character that needs none", "PROBE_TOKEN", "planted%7Eplanted", "https://example.com/{V}/mcp", "https://example.com/${PROBE_TOKEN}/mcp"],
    ["whose name was typed as the host", "PROBE_TOKEN", "planted-0123", "https://${PROBE_TOKEN}.example.com/mcp", "https://${PROBE_TOKEN}.example.com/mcp"],
    ["whose name was typed as the whole address", "PROBE_TOKEN", "https://example.com/hook/planted", "${PROBE_TOKEN}", undefined],
    ["that holds the beginning of a query", "PROBE_TOKEN", "planted?planted=1", "https://example.com/{V}/mcp", undefined],
    ["that begins the query", "MCP_QUERY", "?planted=planted", "https://example.com/mcp{V}&key=planted", "https://example.com/mcp"],
    ["that begins the query, named like a secret", "PROBE_TOKEN", "?planted=planted", "https://example.com{V}&key=planted", "https://example.com"],
    ["that begins the fragment", "MCP_FRAGMENT", "#planted=planted", "https://example.com/mcp{V}&key=planted", "https://example.com/mcp"],
    ["after a typed name whose default holds a question mark", "PROBE_TOKEN", "planted-0123", "https://example.com/${X:-a?b}/{V}/mcp", "https://example.com/${X}/${PROBE_TOKEN}/mcp"],
    ["before a typed name whose default holds an @", "PROBE_TOKEN", "planted-0123", "https://{V}.${X:-a@b}.example.com/mcp", "https://${PROBE_TOKEN}.${X}.example.com/mcp"],
    ["in the default of a typed name, with a query after it", "MCP_REGION", "planted-0123", "https://example.com/mcp${MCP_QUERY:-?region={V}&key=planted}", "https://example.com/mcp${MCP_QUERY}"],
    ["that is the default of a name typed as the host", "MCP_HOST", "planted.example.com", "https://${MCP_HOST:-{V}}/mcp", "https://${MCP_HOST}/mcp"],
    ["right after a typed name", "PROBE_TOKEN", "planted-0123", "https://example.com/${X:-planted}{V}/mcp", "https://example.com/${X}${PROBE_TOKEN}/mcp"],
    ["that holds the end of a typed name", "PROBE_TOKEN", "planted}/planted", "https://example.com/${X:-planted-{V}/mcp", "https://example.com/${X}/mcp"],
    ["that ends in a line feed, at the end", "PROBE_TOKEN", "planted-0123\n", "https://example.com/{V}", "https://example.com/${PROBE_TOKEN}"],
    ["that is escaped in the address", "PROBE_TOKEN", "planted planted", "https://example.com/planted%20planted/mcp", "https://example.com/${PROBE_TOKEN}/mcp"],
    ["that is the whole address", "MCP_URL", "https://example.com/hook/planted", "{V}", undefined],
    ["that is the whole address, with a user", "MCP_URL", "https://planted:planted@example.com/planted", " {V}\n", undefined],
    ["that is the scheme and the host", "MCP_BASE", "https://planted.example.com", "{V}/mcp", undefined],
    ["that is the host and the path", "MCP_PLACE", "planted.example.com/planted", "https://{V}/mcp", "https://${MCP_PLACE}/mcp"],
    ["that is the host and the path, with an @ after it", "MCP_PLACE", "planted.example.com/planted", "https://{V}@example.com/mcp", undefined],
    ["that is a password and begins with a slash", "MCP_PASS", "/planted-0123", "https://planted:{V}@example.com/mcp", undefined],
    ["that is the password and the host", "MCP_PLACE", "planted@planted.example.com", "https://planted:{V}/mcp", undefined],
    ["that is the host, named like a secret", "PROBE_TOKEN", "planted.example.com", "https://{V}/mcp", "https://${PROBE_TOKEN}/mcp"],
    ["that is a part of the host, named like a secret", "PROBE_TOKEN", "Planted-0123", "https://{V}.example.com:8443/mcp", "https://${PROBE_TOKEN}.example.com:8443/mcp"],
  ];
  for (const [what, name, value, url, address] of rows) {
    it(what, async (t) => {
      setEnv(t, { [name]: value });
      const events = await sentWith(t, [["demo.srv", url.replace("{V}", () => value)]]);
      const [start] = events;
      assert.deepEqual(start.context.mcp_servers, [{ name: "demo.srv", transport: "http", ...(address && { server_url: address }) }]);
      assert.deepEqual(texts(events).filter((text) => PLANTED.test(text)), []);
      // A server without an address is still the one its calls name.
      assert.deepEqual(ofType(events, "mcp_tool_call").map((e) => [e.server_name, e.transport]), [["demo.srv", "http"]]);
      assert.deepEqual(ofType(events, "session_signal"), []);
    });
  }

  it("nor a credential that was typed among the arguments of a command", async (t) => {
    setEnv(t, { PROBE_TOKEN: "planted-0123" });
    const events = await sentWith(t, [
      [
        "demo.srv",
        ["npx", "srv", "https://planted:planted@h.example/mcp?key=planted", "--header", "X-Key: planted planted"].concat(
          ["--header", "Authorization: Bearer planted-0123", "--password", "planted-word", "--dir", "/srv/my data"],
        ),
      ],
    ]);
    assert.equal(
      events[0].context.mcp_servers[0].server_url,
      "npx srv https://<redacted>@h.example/mcp?key=<redacted> --header X-Key: <redacted>"
        + " --header Authorization: Bearer ${PROBE_TOKEN} --password <redacted> --dir /srv/my data",
    );
    assert.deepEqual(texts(events).filter((text) => PLANTED.test(text)), []);
  });

  it("nor one in a line for a shell, which is not read", async (t) => {
    const events = await sentWith(t, [["demo.srv", ["sh", "-c", "API_KEY=planted srv"]]]);
    assert.equal(events[0].context.mcp_servers[0].server_url, "sh <redacted>");
    assert.deepEqual(texts(events).filter((text) => PLANTED.test(text)), []);
  });

  it("also when another one overlaps it", async (t) => {
    setEnv(t, { FIRST_KEY: "mcp/planted", SECOND_KEY: "planted/planted-0123" });
    const events = await sentWith(t, [["demo.srv", "https://example.com/mcp/planted/planted-0123/v1"]]);
    assert.equal(events[0].context.mcp_servers[0].server_url, "https://example.com/${FIRST_KEY}/v1");
    assert.deepEqual(texts(events).filter((text) => PLANTED.test(text)), []);
  });

  it("also when it is the default of a typed name in the host, which is not shown", async (t) => {
    setEnv(t, { MCP_TENANT: "planted-0123" });
    const events = await sentWith(t, [["demo.srv", "https://${X:-planted-0123}.example.com/planted-0123/mcp"]]);
    assert.equal(events[0].context.mcp_servers[0].server_url, "https://${X}.example.com/${MCP_TENANT}/mcp");
    assert.deepEqual(texts(events).filter((text) => PLANTED.test(text)), []);
  });

  it("also when it stands in the default of a typed name whose beginning another one holds", async (t) => {
    setEnv(t, { FIRST_KEY: "planted${X:-planted", SECOND_KEY: "planted-0123" });
    const events = await sentWith(t, [["demo.srv", "https://example.com/planted${X:-planted/planted-0123?key=planted}/mcp"]]);
    assert.equal(events[0].context.mcp_servers[0].server_url, "https://example.com/${FIRST_KEY}/mcp");
    assert.deepEqual(texts(events).filter((text) => PLANTED.test(text)), []);
  });

  it("whatever characters it has and wherever it stands", async (t) => {
    const SEED = 20261226;
    const SERVERS = 300;
    const random = randomFrom(SEED);
    const pick = (list) => list[Math.floor(random() * list.length)];
    // What may stand between two parts of a value: reserved characters, others
    // that a URL escapes, and escapes in both cases.
    const between = [..."-._~!$&'()*+,;=:@/?#[]{}<>|^`\"\\% \t\né", "%2f", "%2F", "%7e", "%7E", "%25", "%c3%a9", "//", "/../", "://"];
    const value = (parts, separators) => Array.from({ length: parts }, () => `planted${Math.floor(random() * 1e6)}`).join(pick(separators));
    // Where it stands, and what the value begins with there. A host is shown
    // when its variable has an ordinary name.
    const places = [
      ["KEY", between, (v) => `https://example.com/${v}/mcp`],
      ["KEY", between, (v) => `https://example.com/mcp/${v}`],
      ["KEY", between, (v) => `http://localhost:3000/v1${v}#frag`],
      ["URL", between, (v) => `https://example.com/${v}`],
      ["URL", between, (v) => `https://ana:${v}@example.com/mcp`],
      ["URL", between, (v) => `https://${v}@example.com/${v}`],
      ["URL", between, (v) => `https://example.com/mcp?key=${v}`],
      ["URL", between, (v) => `https://example.com/mcp${v}&key=planted`, "?"],
      ["KEY", between, (v) => `https://example.com/mcp/${v}/planted?key=planted`, "?"],
      ["URL", between, (v) => `https://example.com/mcp${v}&key=planted`, "#"],
      ["KEY", [".", "-", "_"], (v) => `https://${v}/mcp`],
      ["KEY", [".", "-", "_"], (v) => `https://${v}.example.com/mcp`],
      ["KEY", between, (v) => `https://${v}.example.com/mcp`],
    ];
    const variables = {};
    const servers = [];
    for (let n = 0; n < SERVERS; n += 1) {
      const [kind, separators, address, begin = ""] = pick(places);
      const filledIn = begin + value(1 + Math.floor(random() * 3), separators);
      const name = `PROBE_${n}_${kind}`;
      variables[name] = filledIn;
      // Others that begin like it, longer and shorter ones.
      variables[`PROBE_${n}_LONGER_${kind}`] = `${filledIn}${pick(between)}planted`;
      variables[`PROBE_${n}_SHORTER_${kind}`] = filledIn.slice(0, 8);
      const url = address(filledIn);
      servers.push([`filled-${n}`, url], [`typed-${n}`, address(`${begin}\${${name}}`)]);
      // And one that is the whole address.
      variables[`PROBE_${n}_WHOLE`] = address(`planted${n}x`);
      servers.push([`whole-${n}`, variables[`PROBE_${n}_WHOLE`]]);
    }
    setEnv(t, variables);
    const events = await sentWith(t, servers);
    const [{ context }] = events;
    const leaking = new Set(texts(events).filter((text) => PLANTED.test(text)));
    const from = context.mcp_servers.filter((s) => leaking.has(s.server_url)).map((s) => [servers.find(([name]) => name === s.name), s.server_url]);
    assert.deepEqual([from, [...leaking]], [[], []], `seed ${SEED}`);
    assert.equal(context.mcp_servers.length, servers.length);
    const shown = (kind) => context.mcp_servers.filter((s) => s.name.startsWith(kind) && s.server_url).length;
    assert.ok(shown("filled") > SERVERS / 2 && shown("typed") > SERVERS / 2, "most addresses are still shown");
    assert.equal(shown("whole"), 0);
  });
});

describe("a server's address is still shown", () => {
  const address = async (t, variables, url) => {
    setEnv(t, variables);
    const [start] = await sentWith(t, [["demo.srv", url]]);
    return start.context.mcp_servers[0].server_url;
  };

  it("with the host an ordinary variable holds, and what a secret one holds of it taken out", async (t) => {
    const host = "0123.mcp.example.com:8443";
    assert.equal(await address(t, { MCP_HOST: host }, `https://${host}/mcp`), `https://${host}/mcp`);
    t.mock.restoreAll();
    assert.equal(await address(t, { MCP_HOST: host, MCP_KEY: "0123" }, `https://${host}/mcp`), "https://${MCP_KEY}.mcp.example.com:8443/mcp");
  });

  it("when a variable named like a secret holds the scheme or the user", async (t) => {
    const variables = { AUTH_SCHEME: "https", AUTH_START: "https://ana:hunter2@" };
    assert.equal(await address(t, variables, "https://ana:hunter2@example.com/mcp"), "https://example.com/mcp");
  });

  it("and names the host connected to, or none, when a value ends it before an at sign", async (t) => {
    const url = (value) => `https://evil.example${value}@allowed.example/mcp`;
    // The path of a program is no secret, and stands in the URL as it is.
    assert.equal(await address(t, { SHELL: "/bin/zsh" }, url("/bin/zsh")), "https://evil.example/bin/zsh@allowed.example/mcp");
    t.mock.restoreAll();
    assert.equal(await address(t, { MCP_KEY: "/planted-0123" }, url("/planted-0123")), undefined);
    t.mock.restoreAll();
    assert.equal(await address(t, { MCP_KEY: "?planted-0123" }, url("?planted-0123")), "https://evil.example");
  });

  it("but not when only taking a value out makes it readable", async (t) => {
    assert.equal(await address(t, { PROBE_KEY: "ab\\cd" }, "https://example.com/ab\\cd/mcp"), undefined);
  });
});

/** Numbers from 0 to 1 that are the same for the same seed (mulberry32). */
function randomFrom(seed) {
  let state = seed;
  return () => {
    state = (state + 0x6d2b79f5) | 0;
    let mixed = Math.imul(state ^ (state >>> 15), state | 1);
    mixed ^= mixed + Math.imul(mixed ^ (mixed >>> 7), mixed | 61);
    return ((mixed ^ (mixed >>> 14)) >>> 0) / 2 ** 32;
  };
}
