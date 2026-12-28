// tools/claude-sandbox.sh: every live check of the plugin runs through it,
// so these are the rules that keep such a run away from the developer's own
// Claude Code and Flightdeck. A shell script stands in for the binary.
import "./clean_env.mjs";
import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { delimiter, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { randomUUID } from "node:crypto";

import { pollUntil } from "./contract_harness.mjs";

const TESTS = dirname(fileURLToPath(import.meta.url));
const SANDBOX = join(TESTS, "tools", "claude-sandbox.sh");
const SCRIPTS = join(TESTS, "..", "..", "scripts");
const RECORD_CLI = join(SCRIPTS, "record-claude-plugin-cli.sh");
const REFUSED = 2;
// Writes what the sandboxed command sees to the file named by its argument.
const REPORT = `
const { execFileSync } = require("node:child_process");
const claude = execFileSync("claude", { encoding: "utf8" }).trim();
require("node:fs").writeFileSync(process.argv[1], JSON.stringify({ env: process.env, cwd: process.cwd(), claude }));
`;

let root;
let binary;
let report;
before(() => {
  root = realpathSync(mkdtempSync(join(tmpdir(), "fd-sandbox-test-")));
  mkdirSync(join(root, "tmp"));
  binary = join(root, "claude-copy");
  writeFileSync(binary, "#!/bin/sh\necho the copy at $0\n");
  chmodSync(binary, 0o755);
  // The developer's own claude, which must never run.
  mkdirSync(join(root, "own"));
  writeFileSync(join(root, "own", "claude"), "#!/bin/sh\necho the developer's own\n");
  chmodSync(join(root, "own", "claude"), 0o755);
});
after(() => rmSync(root, { recursive: true, force: true }));
beforeEach(() => {
  report = join(root, `${randomUUID()}.json`);
});

function start(args, extraEnv = {}) {
  const env = {
    ...process.env,
    PATH: [join(root, "own"), process.env.PATH].join(delimiter),
    TMPDIR: join(root, "tmp"),
    ANTHROPIC_API_KEY: "sk-test",
    // What a developer's shell exports, all pointing at the real thing.
    HOME: join(root, "own"),
    CLAUDE_CONFIG_DIR: join(root, "own"),
    CLAUDECODE: "1",
    CLAUDE_SESSION_ID: "real-session",
    ANTHROPIC_CLAUDE_SESSION_ID: "real-session",
    CLAUDE_PLUGIN_OPTION_SERVER: "http://localhost:4000",
    FLIGHTDECK_SERVER: "http://localhost:4000",
    FLIGHTDECK_API_URL: "http://localhost:4000/api",
    FLIGHTDECK_TOKEN: "tok_real",
    OTEL_EXPORTER_OTLP_ENDPOINT: "http://localhost:4000",
    XDG_CONFIG_HOME: join(root, "own"),
    ...extraEnv,
  };
  return spawn(SANDBOX, args, { env, cwd: root, timeout: 60_000 });
}

async function sandbox(args, extraEnv) {
  const child = start(args, extraEnv);
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8").on("data", (chunk) => (stdout += chunk));
  child.stderr.setEncoding("utf8").on("data", (chunk) => (stderr += chunk));
  const [status] = await once(child, "close");
  return { status, stdout, stderr, seen: existsSync(report) ? JSON.parse(readFileSync(report, "utf8")) : null };
}

const reporting = () => ["--", process.execPath, "-e", REPORT, report];

function assertRefused(run, reason) {
  assert.equal(run.status, REFUSED, run.stderr);
  assert.match(run.stderr, reason);
  assert.equal(run.seen, null, "the command must not have run");
}

const unsupported = process.platform === "win32" ? "Linux and macOS only" : false;

describe("claude-sandbox.sh", { skip: unsupported }, () => {
  it("runs the command with the copied binary, a throwaway home and no way back to the developer's setup", async () => {
    const { status, stderr, seen } = await sandbox([binary, ...reporting()]);
    assert.equal(status, 0, stderr);
    const scratch = dirname(seen.cwd);
    assert.equal(dirname(scratch), join(root, "tmp"));
    assert.equal(seen.claude, `the copy at ${join(scratch, "bin", "claude")}`);
    assert.equal(seen.env.HOME, join(scratch, "home"));
    assert.equal(seen.env.CLAUDE_CONFIG_DIR, join(scratch, "config"));
    assert.equal(seen.env.DISABLE_UPDATES, "1");
    assert.equal(seen.env.ANTHROPIC_API_KEY, "sk-test");
    const inherited = Object.keys(seen.env).filter((name) =>
      /^(CLAUDE|FLIGHTDECK_|OTEL_|XDG_.*_HOME$|ANTHROPIC_CLAUDE)/.test(name),
    );
    assert.deepEqual(inherited.sort(), ["CLAUDE_CONFIG_DIR", "FLIGHTDECK_SERVER", "FLIGHTDECK_TOKEN"]);
    assert.equal(existsSync(scratch), false, "the scratch directory is deleted at the end");
  });

  it("keeps the developer's shell startup file out of the shells the command starts", async () => {
    const startup = join(root, "startup.sh");
    writeFileSync(startup, "export FLIGHTDECK_SERVER=http://localhost:4000\n");
    const { status, stderr, seen } = await sandbox(
      [binary, "--", "bash", "-c", '"$@"', "bash", process.execPath, "-e", REPORT, report],
      { BASH_ENV: startup, ENV: startup },
    );
    assert.equal(status, 0, stderr);
    assert.notEqual(new URL(seen.env.FLIGHTDECK_SERVER).port, "4000");
    assert.equal(seen.env.BASH_ENV, undefined);
    assert.equal(seen.env.ENV, undefined);
  });

  it("points the plugin at a port nothing listens on when no server is named", async () => {
    const { seen } = await sandbox([binary, ...reporting()]);
    const { hostname, port } = new URL(seen.env.FLIGHTDECK_SERVER);
    assert.equal(hostname, "127.0.0.1");
    assert.notEqual(port, "4000");
    assert.notEqual(seen.env.FLIGHTDECK_TOKEN, "tok_real");
    const socket = connect(Number(port), hostname);
    const [error] = await once(socket, "error");
    assert.equal(error.code, "ECONNREFUSED");
  });

  it("refuses to start when it cannot find a free port", async () => {
    // A Node.js that fails only at opening the port.
    const bin = join(root, "no-port");
    mkdirSync(bin);
    writeFileSync(
      join(bin, "node"),
      `#!/bin/sh\ncase "$*" in\n-p*) echo "$0" ;;\n*createServer*) exit 1 ;;\n*) exec "${process.execPath}" "$@" ;;\nesac\n`,
      { mode: 0o755 },
    );
    const run = await sandbox([binary, ...reporting()], { PATH: [bin, process.env.PATH].join(delimiter) });
    assertRefused(run, /no free port/);
  });

  it("points the plugin at the server and token it is given", async () => {
    const { seen } = await sandbox(["--server", "http://localhost:4420", "--token", "tok_lane", binary, ...reporting()]);
    assert.equal(seen.env.FLIGHTDECK_SERVER, "http://localhost:4420");
    assert.equal(seen.env.FLIGHTDECK_TOKEN, "tok_lane");
  });

  for (const server of [
    "http://localhost:4000",
    "http://127.0.0.1:4000/ingest",
    "http://[::1]:4000/",
    "https://flightdeck.example:4000?x=1",
    // Both are port 4000 to the URL parser the plugin uses.
    "http://localhost:04000",
    "http://localhost:4000\\ingest",
  ]) {
    it(`refuses the server ${server}`, async () => {
      assertRefused(await sandbox(["--server", server, "--token", "t", binary, ...reporting()]), /port 4000/);
    });
  }

  it("refuses a server that is not an http(s) URL", async () => {
    for (const server of ["localhost:4420", "not a url", "ftp://localhost:4420"]) {
      assertRefused(await sandbox(["--server", server, "--token", "t", binary, ...reporting()]), /not an http/);
    }
  });

  it("refuses a server without a token, and a token without a server", async () => {
    assertRefused(await sandbox(["--server", "http://localhost:4420", binary, ...reporting()]), /needs --token/);
    assertRefused(await sandbox(["--token", "t", binary, ...reporting()]), /needs --server/);
  });

  it("refuses to start when claude is not the copy", async () => {
    // The copy cannot be executed, so PATH leads to the developer's own.
    const plain = join(root, "not-executable");
    writeFileSync(plain, "#!/bin/sh\n", { mode: 0o644 });
    assertRefused(await sandbox([plain, ...reporting()]), /not the copy/);
    // An exported shell function comes before PATH.
    assertRefused(await sandbox([binary, ...reporting()], { "BASH_FUNC_claude%%": "() { echo mine; }" }), /not the copy/);
  });

  it("refuses a Windows executable", async () => {
    const exe = join(root, "claude.exe");
    writeFileSync(exe, "MZ\0\0", { mode: 0o755 });
    assertRefused(await sandbox([exe, ...reporting()]), /Windows executable/);
  });

  it("refuses to run without a binary or a command", async () => {
    for (const args of [[], [binary], [binary, "--"], reporting(), [join(root, "missing"), ...reporting()]]) {
      assertRefused(await sandbox(args), /usage|no such file/);
    }
  });

  it("exits with the command's status", async () => {
    assert.equal((await sandbox([binary, "--", "sh", "-c", "exit 7"])).status, 7);
  });

  it("keeps the scratch directory until the processes the command left behind are done", async () => {
    const [started, go, found] = ["started", "go", "found"].map((name) => join(root, name));
    const child = start([
      binary,
      "--",
      "sh",
      "-c",
      '(until [ -e "$1" ]; do sleep 0.1; done; [ -d "$HOME" ] && touch "$2") >/dev/null 2>&1 & touch "$0"',
      started,
      go,
      found,
    ]);
    child.stdout.resume();
    child.stderr.resume();
    const closed = once(child, "close");
    await pollUntil(() => existsSync(started), "the command to finish", 30_000);
    writeFileSync(go, "");
    const [status] = await closed;
    assert.equal(status, 0);
    assert.ok(existsSync(found), "the process left behind still had its home directory");
  });
});

// scripts/record-claude-plugin-cli.sh installs, configures and removes the
// plugin, so it must never reach the developer's own Claude Code.
describe("record-claude-plugin-cli.sh", { skip: unsupported }, () => {
  it("runs nothing outside the sandbox", async () => {
    const ran = join(root, "ran");
    const bin = join(root, "outside");
    mkdirSync(bin);
    writeFileSync(join(bin, "claude"), `#!/bin/sh\ntouch "${ran}"\n`, { mode: 0o755 });
    // With no configuration directory, with the developer's, and with one
    // named as the sandbox names its own.
    for (const config of [undefined, root, join(root, "config")]) {
      const env = { ...process.env, PATH: [bin, process.env.PATH].join(delimiter), CLAUDE_CONFIG_DIR: config };
      if (config === undefined) delete env.CLAUDE_CONFIG_DIR;
      const child = spawn(RECORD_CLI, [], { env, timeout: 60_000 });
      child.stdout.resume();
      child.stderr.resume();
      const [status] = await once(child, "close");
      assert.equal(status, REFUSED, `CLAUDE_CONFIG_DIR=${config}`);
    }
    assert.equal(existsSync(ran), false, "claude must not have run");
  });

  it("prints what every command of the connector answers, without the sandbox's path", async () => {
    const state = join(root, "stand-in");
    const { status, stdout, stderr } = await sandbox([join(SCRIPTS, "fake-claude.sh"), "--", RECORD_CLI], {
      FAKE_CLAUDE_STATE: state,
    });
    assert.equal(status, 0, stderr);
    const plugin = "flightdeck@flightdeck-plugins";
    for (const [command, answer] of [
      ["--version", "(Claude Code)"],
      ["plugin configure --help", "--values-stdin"],
      ["plugin marketplace add --help", "--json"],
      ["plugin list --json", '"id": '],
      ["plugin marketplace list --json", "[]"],
      ["plugin marketplace add flightdeckhq/flightdeck --json", '"outcome":"ok"'],
      [`plugin install ${plugin} --scope user --json`, '"failureCode":"not_found"'],
      [`plugin enable ${plugin}`, "already enabled"],
      [`plugin configure ${plugin} --json`, "No installed plugin"],
      [`plugin configure ${plugin} --values-stdin --json`, "No installed plugin"],
      [`plugin uninstall ${plugin} --scope user --json`, '"failureCode":"not_installed"'],
    ]) {
      const [, after] = stdout.split(`\n$ claude ${command}\n`);
      assert.ok(after, `${command} was not recorded`);
      assert.ok(after.split("\n$ claude ")[0].includes(answer), `${command}: ${after.slice(0, 400)}`);
    }
    assert.ok(!stdout.includes("claude-sandbox."), "the sandbox's path is replaced");
    // The values go on stdin, never on the command line.
    const calls = readFileSync(join(state, "calls.log"), "utf8");
    assert.match(calls, /^stdin: .*"token":"ftd_0{32}"/m);
    assert.doesNotMatch(calls, /^argv: .*ftd_/m);
  });
});
