// What the OpenCode plugin reports of MCP servers and their tools, called by
// the model or by the code of Code Mode's `execute` (ARCHITECTURE.md, Plugin
// (OpenCode) > MCP servers).
import "./clean_env.mjs";
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { Servers } from "../opencode/mcp.mjs";
import { load, recordings } from "./opencode_replay.mjs";
import { changed, delayed, later, ofType, report, reporting, reportServer } from "./opencode_report.mjs";

const server = reportServer();

const CODE_MODE = ["2.0.32", "2.3.2", "2.6.7"].map((version) => `${version}/mcp-code-mode`);

const isHook = (record, name, tool) => record.name === `tool.execute.${name}` && record.data.event.tool === tool;
const ended = ({ name }) => name === "session.tool.success" || name === "session.tool.failed";
const output = ({ content }) => content.tool_output?.content[0].text;
/** An MCP call as what tells it apart: its server, its tool, what it was given and what it gave. */
const told = (call) => [call.server_name, call.tool_name, call.content.tool_input.text, output(call)];

/** The recording with the record `match` finds moved behind the one `after` finds. */
function movedBehind(name, match, after) {
  const recording = load(name);
  const from = recording.records.findIndex(match);
  const [record] = recording.records.splice(from, 1);
  recording.records.splice(recording.records.findIndex(after) + 1, 0, record);
  return recording;
}

describe("a tool of an MCP server", () => {
  for (const name of CODE_MODE) {
    it(`${name}: each call inside an \`execute\` is an event of its own, and the tool beside it one`, async (t) => {
      const { events } = await report(t, server, name);
      const calls = ofType(events, "mcp_tool_call");
      assert.deepEqual(calls.map(told), [["demo.srv", "echo", "one", "one"], ["demo.srv", "echo", "two", "two"]]);
      assert.notEqual(calls[0].id, calls[1].id);
      const reads = load(name).records.filter((r) => isHook(r, "before", "read")).length;
      const tools = ofType(events, "tool_call").map((e) => e.tool_name).sort();
      assert.deepEqual(tools, ["execute", ...Array(reads).fill("read")]);
    });
  }

  it("called by the model has its server, its own name, its time, its arguments and its result", async (t) => {
    const name = "2.6.7/mcp-direct";
    const { events } = await report(t, server, name);
    const [call, ...more] = ofType(events, "mcp_tool_call");
    assert.deepEqual([more, ofType(events, "tool_call")], [[], []]);
    assert.deepEqual(told(call), ["demo.srv", "echo", "one", "one"]);
    assert.deepEqual([call.transport, call.tool_use_id, call.content.provider], ["stdio", "call_1_0", "mcp"]);
    const at = (type) => load(name).records.find((r) => r.name === type).data.created;
    assert.equal(call.duration_ms, at("session.tool.success") - at("session.tool.called"));
  });

  it("inside an `execute` is timed by its own hooks", async (t) => {
    const { events } = await report(t, server, "2.6.7/mcp-code-mode");
    const { records } = load("2.6.7/mcp-code-mode");
    const [began, over] = ["before", "after"].map((what) => records.filter((r) => isHook(r, what, "demo_srv_echo")).map((r) => r.t));
    assert.deepEqual(ofType(events, "mcp_tool_call").map((e) => e.duration_ms), [over[0] - began[0], over[1] - began[1]]);
  });

  it("whose calls share one id is matched by what it was given", async (t) => {
    // On 2.0.32 both have the id of the `execute`; here the second ends first.
    const isAfter = (r) => isHook(r, "after", "demo_srv_echo");
    const recording = movedBehind("2.0.32/mcp-code-mode", isAfter, isAfter);
    const { events } = await report(t, server, recording);
    const calls = ofType(events, "mcp_tool_call");
    assert.deepEqual(calls.map(told), [["demo.srv", "echo", "two", "two"], ["demo.srv", "echo", "one", "one"]]);
    const inOrder = ofType((await report(t, server, "2.0.32/mcp-code-mode")).events, "mcp_tool_call");
    assert.deepEqual(calls.map((e) => e.id), [inOrder[1].id, inOrder[0].id], "the id says which call began first");
  });

  it("is reported the same when the plugin is still busy with what came before", async (t) => {
    for (const name of CODE_MODE) {
      const recording = load(name);
      // Every event and hook up to the end of the `execute` arrives while the
      // plugin waits for an answer.
      let answer;
      const asked = new Promise((resolve) => (answer = resolve));
      const given = (ctx) => ({ ...ctx, integration: { connection: { active: () => asked } } });
      const { replay, sent } = await reporting(t, server, recording, { given, behind: true });
      await replay.until((r) => ended(r) && r.data.data.content[0].text.includes("result"));
      answer(undefined);
      await replay.run();
      const summary = (events) => events.map((e) => [e.event_type, e.tool_name, e.turn_id, e.duration_ms]);
      const events = sent();
      t.mock.restoreAll();
      assert.deepEqual(summary(events), summary((await report(t, server, name)).events), name);
      t.mock.restoreAll();
    }
  });

  it("cut short, or refused by another plugin, failed when its `execute` ended", async (t) => {
    const { events } = await report(t, server, "2.6.7/mcp-cut-short");
    const calls = ofType(events, "mcp_tool_call");
    assert.deepEqual(calls.map((e) => [e.content.tool_input.text, e.error.interrupted]), [["one", false], ["two", true]]);
    const execute = ofType(events, "tool_call").find((e) => e.tool_name === "execute");
    for (const call of calls) assert.equal(call.timestamp, execute.timestamp);
  });

  it("was cut, all of them, when its `execute` was stopped", async (t) => {
    const recording = changed("2.6.7/mcp-cut-short", ({ name, data }) => {
      if (name !== "session.tool.success") return;
      delete data.data.metadata;
      Object.assign(data, { type: "session.tool.failed", data: { ...data.data, error: { type: "aborted", message: "Tool execution interrupted" } } });
    });
    for (const record of recording.records) if (record.data.type === "session.tool.failed") record.name = record.data.type;
    const { events } = await report(t, server, recording);
    assert.deepEqual(ofType(events, "mcp_tool_call").map((e) => e.error.interrupted), [true, true]);
  });

  it("that began before the plugin was there has no time", async (t) => {
    let first = true;
    const recording = changed("2.6.7/mcp-code-mode", (r) => !(isHook(r, "before", "demo_srv_echo") && first && !(first = false)));
    const { events } = await report(t, server, recording);
    const calls = ofType(events, "mcp_tool_call");
    assert.deepEqual(calls.map(told), [["demo.srv", "echo", "one", "one"], ["demo.srv", "echo", "two", "two"]]);
    assert.deepEqual(calls.map((e) => e.duration_ms === null), [true, false]);
  });

  it("is open until the last `execute` of its message ends", async (t) => {
    // A second one beside it, which is over first.
    const recording = load("2.6.7/mcp-code-mode");
    const { records } = recording;
    const place = (name) => records.findIndex((r) => r.name === name && r.data.data.id === "call_1_0");
    const other = (record) => {
      const copy = structuredClone(record);
      copy.data.id += "x";
      copy.data.data.id = "call_other";
      return copy;
    };
    const over = other(records[place("session.tool.success")]);
    const at = records.findIndex((r) => isHook(r, "after", "demo_srv_echo"));
    records.splice(at, 0, { ...over, t: records[at].t });
    for (const name of ["session.tool.called", "session.tool.input.started"]) records.splice(place(name) + 1, 0, other(records[place(name)]));
    const { events } = await report(t, server, recording);
    assert.deepEqual(ofType(events, "mcp_tool_call").map((e) => [output(e), e.error]), [["one", undefined], ["two", undefined]]);
  });
});

describe("a tool of no server, beside an `execute`", () => {
  const isRead = (name) => (r) => isHook(r, name, "read");
  const reads = (events) => ofType(events, "tool_call").filter((e) => e.tool_name === "read");

  it("refused by another plugin is reported once, also before OpenCode said what is inside", async (t) => {
    for (const recording of [
      changed("2.3.2/mcp-code-mode", (r) => !isRead("after")(r)),
      // Its end is told after that of the `execute`.
      (() => {
        const late = changed("2.3.2/mcp-code-mode", (r) => !isRead("after")(r));
        const at = late.records.findIndex(ended);
        const [read] = late.records.splice(at, 1);
        late.records.splice(late.records.findIndex(ended) + 1, 0, read);
        return late;
      })(),
    ]) {
      const { events } = await report(t, server, recording);
      assert.equal(reads(events).length, 1);
      assert.equal(ofType(events, "mcp_tool_call").length, 2);
      t.mock.restoreAll();
    }
  });

  it("whose begin no event told of is not taken for a call inside", async (t) => {
    const recording = changed("2.0.32/read-file", ({ name }) => name !== "session.tool.input.started");
    assert.deepEqual(ofType((await report(t, server, recording)).events, "tool_call"), []);
  });

  it("called by the code of the `execute` is a tool_call too", async (t) => {
    // As one of OpenCode's own, which have a namespace as well.
    const recording = changed("2.6.7/mcp-code-mode", ({ data }) => {
      if (data.event?.info?.options?.namespace) Object.assign(data.event, { tool: "machine_echo", info: { name: "echo", options: { namespace: "machine" } } });
    });
    const { events } = await report(t, server, recording);
    assert.deepEqual(ofType(events, "tool_call").map((e) => e.tool_name), ["read", "machine_echo", "machine_echo", "execute"]);
    assert.deepEqual([ofType(events, "mcp_tool_call"), ofType(events, "session_signal")], [[], []]);
  });
});

describe("a server in no settings, which another plugin added", () => {
  for (const name of ["2.3.2/mcp-code-mode", "2.6.7/mcp-code-mode", "2.6.7/mcp-direct"]) {
    it(`${name}: is found in what OpenCode runs, and once said to have no address`, async (t) => {
      const recording = changed(name, (r) => {
        if (r.name === "mcp.transform") r.data.result = [];
      });
      const { events } = await report(t, server, recording);
      const calls = ofType(events, "mcp_tool_call");
      assert.deepEqual([...new Set(calls.map((e) => `${e.server_name} ${e.tool_name} ${e.transport}`))], ["demo.srv echo null"]);
      const [signal, ...more] = ofType(events, "session_signal");
      assert.deepEqual(more, []);
      assert.deepEqual([signal.signal, signal.signal_data], ["mcp_server_unresolved", { server_name: "demo.srv", tool_name: "echo", source: "unknown" }]);
      assert.equal(events.indexOf(signal), events.indexOf(calls[0]) - 1);
      assert.equal(events[0].context.mcp_servers, undefined);
    });
  }

  it("is not asked for when a built-in tool runs", async (t) => {
    const { replay } = await report(t, server, "2.0.32/read-file");
    assert.deepEqual(replay.calls.filter(({ name }) => name === "mcp.list"), []);
  });
});

describe("which server a tool belongs to", () => {
  const local = (more) => ({ type: "local", command: ["x"], ...more });
  const servers = (...list) => {
    const all = new Servers();
    all.configure(list);
    return all;
  };
  const nameOf = (found) => found && [found.name, found.tool];

  it("is said by the namespace, and without one by the beginning of the name", () => {
    const all = servers(["demo.srv", local()], ["other", { type: "remote", url: "https://example.com" }]);
    assert.deepEqual(nameOf(all.of("demo_srv_echo", { name: "echo", namespace: "demo_srv" })), ["demo.srv", "echo"]);
    assert.deepEqual(nameOf(all.of("demo_srv_echo", null)), ["demo.srv", "echo"]);
    assert.equal(all.of("other_find", null).transport, "http");
    // A namespace decides alone.
    assert.equal(all.of("demo_srv_echo", { name: "srv_echo", namespace: "demo" }), null);
    assert.equal(all.of("read", { name: "read", namespace: undefined }), null);
    assert.equal(all.of("demo", null), null);
  });

  it("is, of several, one that is not turned off, then the longest name, then the first", () => {
    const tool = ["a_b_c", null];
    assert.deepEqual(nameOf(servers(["a", local()], ["a_b", local()]).of(...tool)), ["a_b", "c"]);
    assert.deepEqual(nameOf(servers(["a", local()], ["a_b", local({ disabled: true })]).of(...tool)), ["a", "b_c"]);
    assert.equal(servers(["a.b", local()], ["a_b", local()]).of(...tool).name, "a.b");
    assert.equal(servers(["a.b", local({ disabled: true })], ["a_b", local()]).of("a_b_c", { name: "c", namespace: "a_b" }).name, "a_b");
  });

  it("is one of the settings before one that only runs", () => {
    const all = servers(["a", local()]);
    all.running([{ name: "a_b", status: { status: "connected" } }]);
    assert.deepEqual([all.of("a_b_c", null).name, all.of("a_b_c", null).known], ["a", true]);
    assert.equal(all.of("a_b_c", { name: "c", namespace: "a_b" }).known, false);
  });
});

describe("the servers of a session's context", () => {
  const shown = (settings, env = {}, names = []) => {
    const all = new Servers();
    all.configure([["s", settings]]);
    return all.shown(env, names)[0]?.server_url;
  };
  const remote = (url) => ({ type: "remote", url });

  it("are those that are not turned off, with their address and nothing else of their settings", async (t) => {
    const [start] = (await report(t, server, "2.6.7/mcp-direct")).events;
    assert.deepEqual(start.context.mcp_servers, [
      { name: "demo.srv", transport: "stdio", server_url: "/usr/bin/python3 -m playground._mcp_reference_server" },
    ]);
  });

  it("hold no header, no environment and no query, and no event does", async (t) => {
    const names = recordings().filter((name) => load(name).major === 2 && name.includes("/mcp-"));
    assert.ok(names.length > 6);
    for (const name of names) {
      const recording = changed(name, (r) => {
        if (r.name !== "mcp.transform") return;
        assert.ok(JSON.stringify(r).includes("planted-"));
        for (const [, settings] of r.data.result) settings.disabled = false;
      });
      const { events, box } = await report(t, server, recording);
      const { mcp_servers: servers } = events[0].context;
      assert.equal(servers.find((s) => s.name === "remote.srv").server_url, "https://mcp.example.com/mcp");
      assert.equal(JSON.stringify(events).includes("planted-"), false, name);
      assert.equal(box.log(), "");
      t.mock.restoreAll();
    }
  });

  it("show a URL without its user, password, query and fragment", () => {
    assert.equal(shown(remote("https://ana:hunter2@example.com/mcp?key=k1#frag")), "https://example.com/mcp");
    for (const [url, why] of [
      ["htps://example.com/mcp?key=k1", "its scheme is not one of a URL, so it reads as a command"],
      ["https://?key=k1", "it has no host"],
      [undefined, "the settings hold none"],
    ]) {
      assert.equal(shown(remote(url)), undefined, `one that cannot be read is not shown: ${why}`);
    }
    assert.equal(shown({ type: "local", command: "srv --key=k1" }), undefined, "nor a command that is no list");
  });

  it("show a URL with whitespace around it like any other", () => {
    const planted = "planted-0123456789";
    const addresses = [
      "https://example.com/mcp",
      `https://${planted}@example.com/mcp`,
      `https://ana:${planted}@example.com/mcp`,
      `https://example.com/mcp?key=${planted}`,
      `https://example.com/mcp#${planted}`,
      `https://${planted}:${planted}@example.com/mcp?key=${planted}#${planted}`,
    ];
    for (const [name, space] of [["a space", " "], ["a tab", "\t"], ["a line feed", "\n"]]) {
      for (const address of addresses) {
        for (const url of [space + address, address + space, space + address + space]) {
          assert.equal(shown(remote(url)), "https://example.com/mcp", `${name}: ${JSON.stringify(url)}`);
        }
      }
    }
  });

  it("show a variable OpenCode has filled in by its name", () => {
    const env = { API_KEY: "sk-0123456789", LONGER: "sk-0123456789-and-more", ODD: "p+ss w/rd+(1)" };
    assert.equal(shown({ type: "local", command: ["npx", "srv", "--key=sk-0123456789"] }, env), "npx srv --key=${API_KEY}");
    assert.equal(shown({ type: "local", command: ["srv", "sk-0123456789-and-more"] }, env), "srv ${LONGER}");
    assert.equal(shown({ type: "local", command: ["srv", "p+ss w/rd+(1)"] }, env), "srv ${ODD}");
    assert.equal(shown(remote("https://example.com/sk-0123456789/mcp"), env), "https://example.com/${API_KEY}/mcp");
    assert.equal(shown(remote("https://example.com/p+ss w/rd+(1)/mcp"), env), "https://example.com/${ODD}/mcp");
  });

  it("leave a path, a short value, a name and a host as they are", () => {
    const env = { HOME: "/home/jonathan", WIN: "C:\\Users\\jonathan", USER: "jonathan", PORT: "8080", PGHOST: "localhost" };
    const command = ["node", "/home/jonathan/srv.js", "--port", "8080"];
    assert.equal(shown({ type: "local", command }, env, ["jonathan"]), command.join(" "));
    assert.equal(shown(remote("http://localhost:3000/mcp"), env), "http://localhost:3000/mcp");
    const folders = { PWD: "/srv/project", OLDPWD: "/srv/project/old" };
    assert.equal(shown({ type: "local", command: ["/srv/project/old/run"] }, folders), "/srv/project/old/run");
  });

  it("hide what a variable named like a secret holds, also when it begins like a path or is short", () => {
    // One base64 key in 64 begins with a slash.
    const key = "/bPxRfiCYEXAMPLEKEYnotarealone+Q==";
    for (const name of ["AWS_SECRET", "AZURE_STORAGE_KEY", "gh_token", "DB_PASSWORD", "MYSQL_PWD", "BASIC_AUTH", "MY_CREDENTIAL"]) {
      const env = { HOME: "/home/jonathan", [name]: key };
      const command = ["/home/jonathan/srv", `--with=${key}`];
      assert.equal(shown({ type: "local", command }, env), `/home/jonathan/srv --with=\${${name}}`);
      assert.equal(shown(remote(`https://example.com/v1${key}/mcp`), env), `https://example.com/v1\${${name}}/mcp`);
      for (const value of ["C:\\7x8y9z0aQ", "\\7x8y9z0aQ", "abc4"]) {
        assert.equal(shown({ type: "local", command: ["srv", value] }, { [name]: value }), `srv \${${name}}`);
      }
      for (const value of ["", "1", "srv"]) {
        assert.equal(shown({ type: "local", command: ["srv", "--v1"] }, { [name]: value }), "srv --v1", "too short to be one");
      }
      assert.equal(shown({ type: "local", command: ["srv", "jonathan"] }, { [name]: "jonathan" }, ["jonathan"]), "srv jonathan");
    }
  });

  /** Set variables of the process OpenCode runs in, until the test ends. */
  const setEnv = (t, variables) => {
    Object.assign(process.env, variables);
    t.after(() => {
      for (const name of Object.keys(variables)) delete process.env[name];
    });
  };

  it("are cleaned of the variables of OpenCode's own environment before they are sent", async (t) => {
    const value = "playground._mcp_reference_server";
    setEnv(t, { PROBE_VALUE: value });
    const { events } = await report(t, server, "2.6.7/mcp-direct");
    const [{ server_url: address }] = events[0].context.mcp_servers;
    assert.equal(address, "/usr/bin/python3 -m ${PROBE_VALUE}");
    assert.equal(JSON.stringify(events).includes(value), false);
  });

  it("keep the names of the settings' user and machine, which the event has anyway", async (t) => {
    const [user, hostname] = ["jonathan", "workstation"];
    setEnv(t, { PROBE_USER: user, PROBE_HOST: hostname });
    const command = ["ssh", `${user}@${hostname}`, "srv"];
    const recording = changed("2.6.7/mcp-direct", (r) => {
      if (r.name === "mcp.transform") r.data.result = [["demo.srv", { type: "local", command }]];
    });
    const [start] = (await report(t, server, recording, { saved: { user, hostname } })).events;
    assert.equal(start.context.mcp_servers[0].server_url, "ssh jonathan@workstation srv");
  });

  it("are the new folder's after a move", async (t) => {
    const recording = load("2.6.7/moved");
    for (const [inst, name] of [[0, "old"], [1, "new"]]) {
      recording.records.find((r) => r.inst === inst && r.name === "mcp.transform").data.result = [[name, { type: "local", command: ["x"] }]];
    }
    // Ended in the old folder, so that the new one starts it again.
    const moved = recording.records.findIndex((r) => r.name === "session.moved");
    const away = structuredClone(load("2.6.7/archived").records.find((r) => r.name === "session.archived"));
    away.data.data.sessionID = recording.records[moved].data.data.sessionID;
    recording.records.splice(moved + 1, 0, { ...away, inst: 0, t: recording.records[moved].t, data: { ...away.data, created: recording.records[moved].t } });
    const { events } = await report(t, server, recording);
    assert.deepEqual(ofType(events, "session_start").map((e) => e.context.mcp_servers.map((s) => s.name)), [["old"], ["new"]]);
  });
});

describe("a question about a call inside an `execute`", () => {
  it("is of that call: the time it waited is not the call's", async (t) => {
    for (const [name, first] of [
      ["2.6.7/mcp-asked", (r) => r.name === "permission.replied"],
      // Here the hooks tell of the end before the events tell of the answer.
      ["2.6.7/mcp-asked-rejected", (r) => isHook(r, "after", "demo_srv_echo")],
    ]) {
      const times = async (recording) => {
        const { events } = await report(t, server, recording);
        t.mock.restoreAll();
        return ofType(events, "mcp_tool_call").map((e) => e.duration_ms);
      };
      const recorded = await times(name);
      assert.equal(recorded.length, 2);
      assert.deepEqual(await times(delayed(name, first, 60_000)), recorded, name);
    }
  });

  it("that gets no answer keeps no call back: it is reported when its `execute` ends", async (t) => {
    // The calls end a minute after they asked.
    const recording = delayed("2.6.7/mcp-asked-rejected", (r) => isHook(r, "after", "demo_srv_echo"), 60_000);
    const calls = async (without = () => false) => {
      const records = recording.records.filter((r) => !without(r));
      const { events } = await report(t, server, { ...recording, records: structuredClone(records) });
      t.mock.restoreAll();
      return ofType(events, "mcp_tool_call");
    };
    const isAnswer = (r) => r.name === "permission.replied";
    const answered = await calls();
    const left = await calls(isAnswer);
    const but = ({ id, timestamp, error, content }) => ({ id, timestamp, error, content });
    assert.equal(answered.length, 2);
    assert.deepEqual(left.map(but), answered.map(but));
    // And when no hook tells of their end either.
    const open = await calls((r) => isAnswer(r) || isHook(r, "after", "demo_srv_echo"));
    assert.deepEqual(open.map((e) => e.id).sort(), answered.map((e) => e.id).sort());
    for (const { duration_ms: took } of [...left, ...open]) assert.ok(took < 1000, `${took} ms`);
  });

  it("goes to the other one of two calls with the same input", async (t) => {
    // The second one's answer comes a minute after the first one has ended.
    const recording = load("2.6.7/mcp-asked");
    const answers = recording.records.filter((r) => r.name === "permission.replied");
    recording.records.splice(recording.records.indexOf(answers[1]), 1);
    const at = recording.records.findIndex((r) => isHook(r, "after", "demo_srv_echo")) + 1;
    recording.records.splice(at, 0, answers[1]);
    later(recording, at, 60_000);
    for (const { data } of recording.records) {
      const input = data.event?.input ?? data.data?.metadata?.input;
      if (input?.text) input.text = "same";
    }
    const { events } = await report(t, server, recording);
    for (const { duration_ms: took } of ofType(events, "mcp_tool_call")) assert.ok(took < 1000, `${took} ms`);
  });

  it("goes to the call with the input it names", async (t) => {
    // The second one's question comes first, and waits a minute longer.
    const isAsked = (r) => r.name === "permission.asked";
    const recording = movedBehind("2.6.7/mcp-asked", isAsked, isAsked);
    later(recording, recording.records.findIndex(isAsked) + 1, 60_000);
    const { events } = await report(t, server, recording);
    const [one, two] = ofType(events, "mcp_tool_call");
    assert.deepEqual([output(one), output(two)], ["one", "two"]);
    assert.ok(one.duration_ms > 60_000 && two.duration_ms < 1000, `${one.duration_ms} ${two.duration_ms}`);
  });
});
