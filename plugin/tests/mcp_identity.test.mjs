// contracts/mcp_identity_vectors.json holds the MCP identity algorithm's
// cases. The sensor (sensor/tests/unit/test_mcp_identity.py) and the Go
// package (api/mcpidentity) pass the same ones, so an implementation that
// drifts fails its own suite.

import "./clean_env.mjs";
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import {
  canonicalizeUrl,
  entryMayBeUrl,
  entryTexts,
  fingerprint,
  fingerprintShort,
  matchForm,
  shownForm,
} from "../hooks/scripts/mcp_identity.mjs";

const DOC = JSON.parse(
  readFileSync(new URL("../../contracts/mcp_identity_vectors.json", import.meta.url), "utf8"),
);
const envOf = (vec) => vec.env ?? DOC.env;

describe("contracts/mcp_identity_vectors.json", () => {
  for (const vec of DOC.vectors) {
    it(vec.id, () => {
      assert.equal(matchForm(vec.text, vec.kind, envOf(vec)), vec.match_form);
      const shown = shownForm(vec.text, vec.kind, DOC.server_name);
      assert.equal(shown, vec.shown_form);
      const shownHere = shownForm(vec.text, vec.kind, DOC.server_name, envOf(vec));
      assert.equal(shownHere, vec.shown_form_with_env ?? vec.shown_form);
      assert.ok(!(shown + shownHere).includes(DOC.secret));
      if (vec.stored_form == null) return;
      // An entry the API returns matches and is shown as the text typed.
      assert.equal(matchForm(vec.stored_form, "entry", envOf(vec)), vec.match_form);
      assert.equal(shownForm(vec.stored_form, "entry", DOC.server_name), vec.shown_form);
    });
  }

  for (const vec of DOC.older_entries) {
    it(`the texts an entry stands for: ${vec.id}`, () => {
      assert.deepEqual(entryTexts(vec.stored), vec.stands_for);
    });
  }

  for (const vec of DOC.fingerprints) {
    it(`fingerprint of ${vec.id}`, () => {
      assert.equal(fingerprint(vec.address, vec.name), vec.full);
      assert.equal(fingerprintShort(vec.address, vec.name), vec.short);
    });
  }
});

describe("canonicalizeUrl", () => {
  it("reads an entry in the process environment", () => {
    process.env.FLIGHTDECK_TEST_HOST = "h.example";
    try {
      assert.equal(
        canonicalizeUrl("HTTPS://${FLIGHTDECK_TEST_HOST}:443/x"),
        "https://h.example/x",
      );
    } finally {
      delete process.env.FLIGHTDECK_TEST_HOST;
    }
  });

  it("does not throw on an unreadable URL", () => {
    assert.equal(canonicalizeUrl("https://example.com:99999/mcp"), "named://unreadable/unnamed");
  });
});

describe("entryMayBeUrl", () => {
  // The sensor's suite (test_mcp_identity.py) has the same rows.
  const rows = [
    ["https://h.example/mcp", {}, true],
    ["stdio://wss://h.example/mcp", {}, true],
    // Unreadable, and a URL all the same.
    ["https:/h.example", {}, true],
    ["npx srv ${X}", {}, false],
    ["named://claude.ai/Gmail", {}, false],
    ["${X}/mcp", { X: "https://h.example" }, true],
    ["${X}/mcp", { X: "/opt/srv" }, false],
    ["${X:-https://h.example}/mcp", {}, true],
    ["${X:-npx} srv", {}, false],
    // Not set here: it may be a URL where it is.
    ["${X}/mcp", {}, true],
    ["htt${X}/mcp", {}, true],
    ["npx-${X}/mcp", {}, false],
  ];
  for (const [text, env, expected] of rows) {
    it(`${text} with ${JSON.stringify(env)}: ${expected}`, () => {
      assert.equal(entryMayBeUrl(text, env), expected);
    });
  }
});

it("an unreadable URL is shown under the server's name", () => {
  const text = "https://u:p@ex\u00e4mple.com/mcp";
  assert.equal(shownForm(text, "url", " Maps \t two "), "named://unreadable/Maps two");
  assert.equal(shownForm(text, "url", ""), "named://unreadable/unnamed");
});

describe("standalone edge cases", () => {
  it("empty input is treated as stdio with empty body", () => {
    assert.equal(canonicalizeUrl(""), "stdio://");
  });

  it("whitespace-only input collapses to empty stdio body", () => {
    assert.equal(canonicalizeUrl("   \t  \n "), "stdio://");
  });

  it("explicit stdio:// prefix is not double-prefixed", () => {
    assert.equal(
      canonicalizeUrl("stdio://npx package"),
      "stdio://npx package",
    );
  });

  it("0x00 separator prevents collision between (a.com,bservice) and (a.combservice,'')", () => {
    const a = fingerprint("https://a.com", "bservice");
    const b = fingerprint("https://a.combservice", "");
    assert.notEqual(a, b);
  });

  it("Unicode name hashes deterministically", () => {
    const canon = "https://example.com";
    const one = fingerprint(canon, "ñame");
    const two = fingerprint(canon, "ñame");
    assert.equal(one, two);
    assert.equal(one.length, 64);
  });

  it("fingerprintShort is the 16-char prefix of fingerprint", () => {
    const canon = "https://example.com/api";
    const name = "test";
    assert.equal(
      fingerprintShort(canon, name),
      fingerprint(canon, name).slice(0, 16),
    );
  });

  it("canonicalizeUrl rejects non-string input", () => {
    assert.throws(() => canonicalizeUrl(null), TypeError);
    assert.throws(() => canonicalizeUrl(42), TypeError);
  });

  it("fingerprint rejects non-string canonicalUrl", () => {
    assert.throws(() => fingerprint(null, "name"), TypeError);
  });

  it("fingerprint rejects non-string name", () => {
    assert.throws(() => fingerprint("https://example.com", null), TypeError);
  });

  it("HTTP default port :80 strips on http:// (mirrors fixture's :443 case)", () => {
    assert.equal(
      canonicalizeUrl("http://example.com:80/api"),
      "http://example.com/api",
    );
  });

  it("$VAR (no braces) env-var resolves the same way as ${VAR}", () => {
    process.env.FLIGHTDECK_TEST_DOLLAR_FORM = "/x";
    try {
      assert.equal(
        canonicalizeUrl("cmd $FLIGHTDECK_TEST_DOLLAR_FORM/data"),
        "stdio://cmd /x/data",
      );
    } finally {
      delete process.env.FLIGHTDECK_TEST_DOLLAR_FORM;
    }
  });
});
