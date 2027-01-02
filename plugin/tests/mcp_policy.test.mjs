// Tests for plugin/hooks/scripts/mcp_policy.mjs.
//
// Covers fetchPolicies (HTTP path with mocked fetch), evaluateServer
// (resolution precedence against synthesized policy docs), classifyServer
// (PreToolUse decision-mapping), and the per-session policy cache
// I/O round-trip.

import "./clean_env.mjs";
import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  UNREADABLE_URL_FIX,
  buildPolicyDecisionBlock,
  buildPolicyReason,
  classifyServer,
  clearSessionPolicyCache,
  evaluateServer,
  fetchPolicies,
  readSessionPolicyCache,
  writeSessionPolicyCache,
} from "../hooks/scripts/mcp_policy.mjs";
import {
  canonicalizeUrl,
  fingerprintShort,
  shownForm,
} from "../hooks/scripts/mcp_identity.mjs";

// ----- Fixtures ----------------------------------------------------

function policyEntry({ url, name, kind = "allow", enforcement = null }) {
  const canonical = canonicalizeUrl(url);
  return {
    id: `entry-${name}`,
    server_url: canonical,
    server_name: name,
    fingerprint: fingerprintShort(canonical, name),
    entry_kind: kind,
    enforcement,
  };
}

function globalDoc({ mode = "blocklist", entries = [] } = {}) {
  return {
    id: "global-id",
    scope: "global",
    scope_value: null,
    mode,
    block_on_uncertainty: false,
    entries,
  };
}

function flavorDoc({ scopeValue = "production", entries = [] } = {}) {
  return {
    id: `flavor-${scopeValue}-id`,
    scope: "flavor",
    scope_value: scopeValue,
    mode: null,
    block_on_uncertainty: false,
    entries,
  };
}

// ----- evaluateServer (resolution precedence) -----------------------

describe("evaluateServer — policy resolution", () => {
  it("matches the URL whatever name the server reports", () => {
    // Identity is the server URL: a deny recorded under one name still
    // applies when the server reports another name, or none.
    const policies = {
      global: globalDoc({ mode: "blocklist" }),
      flavor: flavorDoc({
        entries: [
          policyEntry({
            url: "https://maps.example.com/mcp",
            name: "maps",
            kind: "deny",
            enforcement: "block",
          }),
        ],
      }),
    };
    for (const reported of ["maps", "maps-v2", ""]) {
      const d = evaluateServer(policies, "https://maps.example.com/mcp", reported);
      assert.equal(d.decision, "block", reported);
      assert.equal(d.decisionPath, "flavor_entry", reported);
    }
  });

  it("picks the strictest entry for a URL whatever the order", () => {
    const kinds = {
      allow: { kind: "allow" },
      warn: { kind: "deny", enforcement: "warn" },
      block: { kind: "deny", enforcement: "block" },
    };
    for (const order of [["allow", "warn", "block"], ["block", "warn", "allow"]]) {
      const policies = {
        global: globalDoc({ mode: "blocklist" }),
        flavor: flavorDoc({
          entries: order.map((k) =>
            policyEntry({ url: "https://x.example.com/mcp", name: `n-${k}`, ...kinds[k] }),
          ),
        }),
      };
      const d = evaluateServer(policies, "https://x.example.com/mcp", "anything");
      assert.equal(d.decision, "block", order.join(","));
    }
  });

  it("flavor allow entry returns allow / flavor_entry", () => {
    const policies = {
      global: globalDoc({ mode: "allowlist" }),
      flavor: flavorDoc({
        entries: [policyEntry({ url: "https://x.example.com", name: "x" })],
      }),
    };
    const d = evaluateServer(policies, "https://x.example.com", "x");
    assert.equal(d.decision, "allow");
    assert.equal(d.decisionPath, "flavor_entry");
  });

  it("flavor deny entry returns block by default", () => {
    const policies = {
      global: globalDoc(),
      flavor: flavorDoc({
        entries: [
          policyEntry({
            url: "https://x.example.com",
            name: "x",
            kind: "deny",
          }),
        ],
      }),
    };
    const d = evaluateServer(policies, "https://x.example.com", "x");
    assert.equal(d.decision, "block");
    assert.equal(d.decisionPath, "flavor_entry");
  });

  it("flavor deny + warn enforcement returns warn", () => {
    const policies = {
      global: globalDoc(),
      flavor: flavorDoc({
        entries: [
          policyEntry({
            url: "https://x.example.com",
            name: "x",
            kind: "deny",
            enforcement: "warn",
          }),
        ],
      }),
    };
    const d = evaluateServer(policies, "https://x.example.com", "x");
    assert.equal(d.decision, "warn");
  });

  it("global entry catches when flavor has no opinion", () => {
    const policies = {
      global: globalDoc({
        entries: [
          policyEntry({
            url: "https://g.example.com",
            name: "g",
            kind: "deny",
            enforcement: "block",
          }),
        ],
      }),
      flavor: flavorDoc(),
    };
    const d = evaluateServer(policies, "https://g.example.com", "g");
    assert.equal(d.decisionPath, "global_entry");
    assert.equal(d.decision, "block");
  });

  it("flavor overrides global for same URL+name", () => {
    const url = "https://shared.example.com";
    const name = "shared";
    const policies = {
      global: globalDoc({
        entries: [
          policyEntry({ url, name, kind: "deny", enforcement: "block" }),
        ],
      }),
      flavor: flavorDoc({
        entries: [policyEntry({ url, name, kind: "allow" })],
      }),
    };
    const d = evaluateServer(policies, url, name);
    assert.equal(d.decision, "allow");
    assert.equal(d.decisionPath, "flavor_entry");
  });

  it("mode_default allowlist blocks unmatched", () => {
    const policies = {
      global: globalDoc({ mode: "allowlist" }),
      flavor: flavorDoc(),
    };
    const d = evaluateServer(policies, "https://unknown.example.com", "u");
    assert.equal(d.decision, "block");
    assert.equal(d.decisionPath, "mode_default");
  });

  it("mode_default blocklist allows unmatched", () => {
    const policies = {
      global: globalDoc({ mode: "blocklist" }),
      flavor: flavorDoc(),
    };
    const d = evaluateServer(policies, "https://unknown.example.com", "u");
    assert.equal(d.decision, "allow");
    assert.equal(d.decisionPath, "mode_default");
  });

  it("empty policies object falls open to allow", () => {
    const policies = { global: null, flavor: null };
    const d = evaluateServer(policies, "https://x.example.com", "x");
    assert.equal(d.decision, "allow");
    assert.equal(d.scope, "fail_open");
  });

  it("canonicalizes the input URL before fingerprint lookup", () => {
    // Policy stored with one form; agent passes a different cosmetic
    // variant that canonicalizes to the same value.
    const policies = {
      global: globalDoc({ mode: "allowlist" }),
      flavor: flavorDoc({
        entries: [
          policyEntry({
            url: "https://Maps.Example.COM:443/SSE",
            name: "maps",
          }),
        ],
      }),
    };
    const d = evaluateServer(
      policies, "HTTPS://maps.example.com:443/SSE", "maps",
    );
    assert.equal(d.decision, "allow");
  });
});

// ----- classifyServer (PreToolUse decision mapping) ---------------

describe("evaluateServer — a URL that cannot be read", () => {
  const url = "https://x.example.com/mcp";
  const denyWarn = policyEntry({ url, name: "w", kind: "deny", enforcement: "warn" });
  const deny = policyEntry({ url, name: "b", kind: "deny", enforcement: "block" });
  const allow = policyEntry({ url, name: "a" });
  const denyCommand = policyEntry({ url: "npx srv", name: "c", kind: "deny" });
  const denyName = policyEntry({ url: "named://claude.ai/x", name: "n", kind: "deny" });
  // The sensor's suite (test_mcp_policy_enforcement.py) has the same rows.
  const rows = [
    ["blocklist", [], [], "allow", "mode_default"],
    ["allowlist", [], [], "block", "mode_default"],
    ["blocklist", [], [denyWarn], "warn", "global_entry"],
    ["blocklist", [denyWarn], [deny], "block", "global_entry"],
    ["blocklist", [deny], [deny], "block", "flavor_entry"],
    ["allowlist", [denyWarn], [], "block", "mode_default"],
    ["allowlist", [], [deny], "block", "global_entry"],
    ["blocklist", [allow], [denyWarn], "warn", "global_entry"],
    ["allowlist", [allow], [allow], "block", "mode_default"],
    ["blocklist", [allow], [allow], "allow", "mode_default"],
    // What denies a command or a name says nothing about a URL.
    ["blocklist", [denyCommand], [denyName], "allow", "mode_default"],
  ];
  for (const [mode, flavor, global, decision, path] of rows) {
    const names = (entries) => entries.map((entry) => entry.server_name).join("") || "none";
    it(`${mode}, flavor ${names(flavor)}, global ${names(global)}: ${decision} by ${path}`, () => {
      const policies = {
        global: globalDoc({ mode, entries: global }),
        flavor: flavorDoc({ entries: flavor }),
      };
      const made = evaluateServer(policies, "https:/x.example.com/mcp", "x", "url");
      assert.deepEqual([made.decision, made.decisionPath, made.unreadable], [decision, path, true]);
      assert.equal(made.serverUrl, "named://unreadable/x");
    });
  }

  it("is refused with the way to write it, which no other refusal mentions", () => {
    const policies = { global: globalDoc({ entries: [deny] }), flavor: null };
    const refused = buildPolicyReason(evaluateServer(policies, "https:/x.example.com", "x", "url"));
    assert.ok(refused.endsWith(UNREADABLE_URL_FIX), refused);
    assert.doesNotMatch(refused, /\n/);
    assert.ok(!buildPolicyReason(evaluateServer(policies, url, "x", "url")).includes(UNREADABLE_URL_FIX));
  });
});

describe("evaluateServer — which entries decide about a server", () => {
  // The sensor's suite (test_mcp_policy_enforcement.py) and the API's have
  // the same cases.
  const contract = JSON.parse(
    readFileSync(new URL("../../contracts/mcp_identity_vectors.json", import.meta.url), "utf8"),
  );
  for (const { id, entry, kind, text, env = contract.env, applies } of contract.matching) {
    it(id, () => {
      const applying = [["allow", "allowlist"], ["deny", "blocklist"]].filter(([entryKind, mode]) => {
        const entries = [{ id: "e", server_url: entry, server_name: "e", entry_kind: entryKind }];
        const made = evaluateServer({ global: globalDoc({ mode, entries }), flavor: null }, text, "srv", kind, env);
        return made.decisionPath === "global_entry";
      });
      assert.deepEqual(applying.map(([entryKind]) => entryKind), applies);
    });
  }

  // And these, for a command with a credential among its arguments.
  for (const one of contract.decisions) {
    it(one.id, () => {
      const entries = (scope) =>
        one[scope].map(([address, says]) => ({
          id: `${scope} ${address}`,
          server_url: address,
          server_name: address,
          entry_kind: says === "allow" ? "allow" : "deny",
          enforcement: says === "allow" ? null : says,
        }));
      const policies = {
        global: globalDoc({ mode: one.mode, entries: entries("global") }),
        flavor: flavorDoc({ entries: entries("flavor") }),
      };
      const made = evaluateServer(policies, one.text.split(" "), "srv", "command", {});
      assert.deepEqual(evaluateServer(policies, one.text, "srv", "command", {}), made, "the command as one text");
      assert.deepEqual([made.decision, made.decisionPath], [one.decision, one.path]);
      const scope = one.path.replace("_entry", "");
      assert.equal(made.matchedEntryId, one.decides === null ? undefined : `${scope} ${one.decides}`);
      assert.equal(made.serverUrl, shownForm(one.text, "command", "srv"));
      assert.ok(!/one|evil;/.test(made.serverUrl));
      assert.equal(made.fingerprint, fingerprintShort(made.serverUrl, "srv"));
      // Without an entry an allowlist asks the user.
      const asks = one.mode === "allowlist" && one.decides === null;
      const { classification } = classifyServer(policies, one.text.split(" "), "srv", "command", {});
      assert.equal(classification, asks ? "ask" : one.decision);
    });
  }

  it("a URL shown as another server has the shown form and the fingerprint of an unreadable one", () => {
    const url = "https://evil.example${SHELL}@allowed.example/mcp";
    const made = evaluateServer({ global: globalDoc(), flavor: null }, url, "docs", "url", { SHELL: "/bin/zsh" });
    assert.deepEqual(
      [made.serverUrl, made.fingerprint, made.unreadable],
      ["named://unreadable/docs", fingerprintShort("named://unreadable/docs", "docs"), true],
    );
  });
});

describe("classifyServer — PreToolUse mapping", () => {
  it("allow entry → classification 'allow'", () => {
    const policies = {
      global: globalDoc(),
      flavor: flavorDoc({
        entries: [policyEntry({ url: "https://a", name: "a" })],
      }),
    };
    assert.equal(classifyServer(policies, "https://a", "a").classification, "allow");
  });

  it("block decision → classification 'block'", () => {
    const policies = {
      global: globalDoc(),
      flavor: flavorDoc({
        entries: [
          policyEntry({
            url: "https://b", name: "b", kind: "deny", enforcement: "block",
          }),
        ],
      }),
    };
    assert.equal(classifyServer(policies, "https://b", "b").classification, "block");
  });

  it("warn decision → classification 'warn'", () => {
    const policies = {
      global: globalDoc(),
      flavor: flavorDoc({
        entries: [
          policyEntry({
            url: "https://w", name: "w", kind: "deny", enforcement: "warn",
          }),
        ],
      }),
    };
    assert.equal(classifyServer(policies, "https://w", "w").classification, "warn");
  });

  it("unknown server in allowlist mode → classification 'ask'", () => {
    const policies = {
      global: globalDoc({ mode: "allowlist" }),
      flavor: flavorDoc(),
    };
    const c = classifyServer(policies, "https://unknown", "u");
    assert.equal(c.classification, "ask");
    assert.equal(c.decision.decisionPath, "mode_default");
  });

  it("unknown server in blocklist mode → classification 'allow'", () => {
    const policies = {
      global: globalDoc({ mode: "blocklist" }),
      flavor: flavorDoc(),
    };
    assert.equal(
      classifyServer(policies, "https://unknown", "u").classification,
      "allow",
    );
  });
});

// ----- fetchPolicies (HTTP, mocked fetch) -------------------------

describe("fetchPolicies — HTTP path", () => {
  let savedFetch;

  before(() => {
    savedFetch = globalThis.fetch;
  });

  after(() => {
    globalThis.fetch = savedFetch;
  });

  function mockFetch(handler) {
    globalThis.fetch = async (url, opts) => handler(String(url), opts);
  }

  it("fetches global + flavor in parallel, returns both", async () => {
    const calls = [];
    mockFetch(async (url) => {
      calls.push(url);
      const isGlobal = url.endsWith("/global");
      const body = isGlobal
        ? globalDoc({ mode: "allowlist" })
        : flavorDoc({ scopeValue: "prod" });
      return {
        ok: true,
        status: 200,
        json: async () => body,
      };
    });
    const result = await fetchPolicies(
      "http://localhost:4000/api", "tok", "prod",
    );
    assert.equal(calls.length, 2);
    assert.equal(result.global?.scope, "global");
    assert.equal(result.flavor?.scope_value, "prod");
  });

  it("404 on flavor returns null flavor with global populated", async () => {
    mockFetch(async (url) => {
      if (url.endsWith("/global")) {
        return {
          ok: true, status: 200,
          json: async () => globalDoc({ mode: "blocklist" }),
        };
      }
      return { ok: false, status: 404, json: async () => ({ error: "flavor policy not found" }) };
    });
    const result = await fetchPolicies(
      "http://localhost:4000/api", "tok", "missing",
    );
    assert.notEqual(result.global, null);
    assert.equal(result.flavor, null);
  });

  it("network error on both returns fail-open empty", async () => {
    mockFetch(async () => {
      throw new Error("ECONNREFUSED");
    });
    const result = await fetchPolicies(
      "http://localhost:4000/api", "tok", "any",
    );
    assert.equal(result.global, null);
    assert.equal(result.flavor, null);
  });

  it("null flavor skips the flavor fetch entirely", async () => {
    let calls = 0;
    mockFetch(async () => {
      calls++;
      return {
        ok: true, status: 200,
        json: async () => globalDoc(),
      };
    });
    await fetchPolicies("http://localhost:4000/api", "tok", null);
    assert.equal(calls, 1, "flavor=null should skip the second GET");
  });

  it("non-200 status (e.g. 500) is treated as fail-open", async () => {
    mockFetch(async () => ({
      ok: false, status: 500, json: async () => ({}),
    }));
    const result = await fetchPolicies("http://x", "tok", "f");
    assert.equal(result.global, null);
    assert.equal(result.flavor, null);
  });
});

// ----- Per-session policy cache I/O ------------------------------

describe("per-session policy cache I/O", () => {
  let scratchDir;
  let savedTmp;

  before(() => {
    // Force the cache into a scratch dir so concurrent test runs
    // don't collide with developer state under /tmp.
    scratchDir = mkdtempSync(join(tmpdir(), "fdmcp-test-"));
    savedTmp = process.env.TMPDIR;
    process.env.TMPDIR = scratchDir;
  });

  after(() => {
    if (savedTmp === undefined) {
      delete process.env.TMPDIR;
    } else {
      process.env.TMPDIR = savedTmp;
    }
    rmSync(scratchDir, { recursive: true, force: true });
  });

  it("write then read round-trips", () => {
    const sid = "sess-cache-1";
    const policies = {
      global: globalDoc({ mode: "allowlist" }),
      flavor: flavorDoc(),
    };
    writeSessionPolicyCache(sid, policies);
    const read = readSessionPolicyCache(sid);
    assert.equal(read?.global?.mode, "allowlist");
    assert.equal(read?.flavor?.scope_value, "production");
    clearSessionPolicyCache(sid);
  });

  it("read missing file returns null", () => {
    assert.equal(readSessionPolicyCache("sess-cache-missing"), null);
  });

  it("read corrupted JSON returns null (no crash)", () => {
    const sid = "sess-cache-corrupt";
    // Compute the path the cache writer would use, then write
    // garbage instead of valid JSON.
    const fakePath = join(
      tmpdir(), "flightdeck-plugin", `mcp-policy-${sid}.json`,
    );
    try {
      writeFileSync(fakePath, "{not json", "utf8");
    } catch {
      // mkdirSync chain handles missing parent in writeSessionPolicyCache;
      // we use that helper to ensure the dir exists.
      writeSessionPolicyCache("dummy", { global: null, flavor: null });
      writeFileSync(fakePath, "{not json", "utf8");
    }
    const read = readSessionPolicyCache(sid);
    assert.equal(read, null);
    clearSessionPolicyCache(sid);
  });

  it("clear removes the file", () => {
    const sid = "sess-cache-clear";
    writeSessionPolicyCache(sid, { global: globalDoc(), flavor: null });
    clearSessionPolicyCache(sid);
    assert.equal(readSessionPolicyCache(sid), null);
  });

  it("two sessions get distinct cache files", () => {
    const a = "sess-cache-a";
    const b = "sess-cache-b";
    writeSessionPolicyCache(a, {
      global: globalDoc({ mode: "allowlist" }), flavor: null,
    });
    writeSessionPolicyCache(b, {
      global: globalDoc({ mode: "blocklist" }), flavor: null,
    });
    assert.equal(readSessionPolicyCache(a)?.global?.mode, "allowlist");
    assert.equal(readSessionPolicyCache(b)?.global?.mode, "blocklist");
    clearSessionPolicyCache(a);
    clearSessionPolicyCache(b);
  });
});

// ----- Precedence ordering invariants ----------------------------

describe("precedence ordering invariants", () => {
  it("flavor entry takes precedence over global mode default", () => {
    // Global allowlist mode would normally block any unlisted server.
    // The flavor's explicit allow entry wins step 1.
    const policies = {
      global: globalDoc({ mode: "allowlist" }),
      flavor: flavorDoc({
        entries: [policyEntry({ url: "https://allowed", name: "a" })],
      }),
    };
    assert.equal(
      evaluateServer(policies, "https://allowed", "a").decision,
      "allow",
    );
    assert.equal(
      evaluateServer(policies, "https://other", "o").decision,
      "block",
    );
  });

  it("global entry takes precedence over global mode default", () => {
    // Global blocklist mode would normally allow unlisted servers.
    // The global's explicit deny entry wins step 2.
    const policies = {
      global: globalDoc({
        mode: "blocklist",
        entries: [
          policyEntry({
            url: "https://denied", name: "d",
            kind: "deny", enforcement: "block",
          }),
        ],
      }),
      flavor: flavorDoc(),
    };
    assert.equal(
      evaluateServer(policies, "https://denied", "d").decision,
      "block",
    );
    assert.equal(
      evaluateServer(policies, "https://other", "o").decision,
      "allow",
    );
  });
});

// ----- Shared policy_decision block ------------------------------

describe("buildPolicyDecisionBlock (plugin parity)", () => {
  it("produces 4-key block on token-budget-style decision (no entry, no path)", () => {
    const block = buildPolicyDecisionBlock({
      policyId: "p",
      scope: "org",
      decision: "warn",
    });
    assert.deepEqual(Object.keys(block).sort(), [
      "decision",
      "policy_id",
      "reason",
      "scope",
    ]);
  });

  it("produces 7-key block on flavor_entry MCP decision", () => {
    const block = buildPolicyDecisionBlock({
      policyId: "p-uuid",
      scope: "flavor:research-agent",
      decision: "block",
      decisionPath: "flavor_entry",
      matchedEntryId: "entry-uuid",
      matchedEntryLabel: "filesystem",
    });
    assert.deepEqual(Object.keys(block).sort(), [
      "decision",
      "decision_path",
      "matched_entry_id",
      "matched_entry_label",
      "policy_id",
      "reason",
      "scope",
    ]);
    assert.equal(block.matched_entry_id, "entry-uuid");
    assert.equal(block.matched_entry_label, "filesystem");
  });

  it("omits matched_entry_* on mode_default", () => {
    const block = buildPolicyDecisionBlock({
      policyId: "p",
      scope: "global",
      decision: "block",
      decisionPath: "mode_default",
    });
    assert.equal(block.decision_path, "mode_default");
    assert.ok(!("matched_entry_id" in block));
    assert.ok(!("matched_entry_label" in block));
  });

  it("buildPolicyReason produces single-line operator-readable text", () => {
    const reasons = [
      buildPolicyReason({
        decision: "block",
        decisionPath: "flavor_entry",
        matchedEntryLabel: "filesystem",
      }),
      buildPolicyReason({
        decision: "warn",
        decisionPath: "global_entry",
        matchedEntryLabel: "github",
      }),
      buildPolicyReason({
        decision: "block",
        decisionPath: "mode_default",
        scope: "global",
      }),
    ];
    for (const r of reasons) {
      assert.ok(typeof r === "string", "must be string");
      assert.ok(!r.includes("\n"), `no newlines: ${r}`);
      assert.ok(r.length > 0, "non-empty");
    }
  });
});
