#!/usr/bin/env node
// Prints what changed in Claude Code's hook inputs and outputs between two
// versions, from the types the Agent SDK ships. No model call, no login:
//
//   node plugin/tests/tools/hook-types/diff.mjs 2.1.316 2.1.358
//
// Agent SDK 0.3.N bundles Claude Code 2.1.N, so either numbering is
// accepted. The two packages are downloaded from the npm registry, checked
// against the registry's hash and read in memory. Nothing of them is
// written to disk or may be committed: the SDK's licence reserves all
// rights.
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { realpathSync } from "node:fs";
import { fileURLToPath } from "node:url";

const PACKAGE = "https://registry.npmjs.org/@anthropic-ai/claude-agent-sdk";
const TYPES_FILE = "package/sdk.d.ts";
// The types file is about 0.5 MB; this only bounds a wrong package.
const MAX_TYPES_BYTES = 64 * 1024 * 1024;
// One package is tens of megabytes; this ends a stalled download.
const DOWNLOAD_TIMEOUT_MS = 180_000;
const HOOK_TYPE =
  /^export declare type (\w*(?:HookInput|HookSpecificOutput)|SyncHookJSONOutput|AsyncHookJSONOutput|ExitReason|HookEvent)\b/;

/** The Agent SDK version that bundles a Claude Code version. */
export function sdkVersion(version) {
  const match = /^(?:2\.1|0\.3)\.(\d+)$/.exec(version ?? "");
  if (!match) throw new Error(`not a version of Claude Code (2.1.N) or the Agent SDK (0.3.N): ${version}`);
  return `0.3.${match[1]}`;
}

/** The hook type declarations of an ``sdk.d.ts``: name to its lines. */
export function hookTypes(source) {
  const types = new Map();
  const lines = source.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const name = HOOK_TYPE.exec(lines[i])?.[1];
    if (!name) continue;
    const start = i;
    // A declaration ends on its own first line or on the first line that
    // closes at column 0.
    const ends = (line, first) => line.endsWith(";") && (first || /^\S/.test(line));
    while (i < lines.length - 1 && !ends(lines[i], i === start)) i += 1;
    types.set(name, lines.slice(start, i + 1));
  }
  return types;
}

/** The lines only in ``a`` (``-``) and only in ``b`` (``+``), in order. */
export function lineDiff(a, b) {
  // common[i][j]: the longest common subsequence of a[i..] and b[j..].
  const common = Array.from({ length: a.length + 1 }, () => new Array(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) {
      common[i][j] = a[i] === b[j] ? common[i + 1][j + 1] + 1 : Math.max(common[i + 1][j], common[i][j + 1]);
    }
  }
  const out = [];
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      i += 1;
      j += 1;
    } else if (j >= b.length || (i < a.length && common[i + 1][j] >= common[i][j + 1])) {
      out.push(`-${a[i]}`);
      i += 1;
    } else {
      out.push(`+${b[j]}`);
      j += 1;
    }
  }
  return out;
}

/** The report for two ``sdk.d.ts`` texts. */
export function report(oldSource, newSource) {
  const before = hookTypes(oldSource);
  const after = hookTypes(newSource);
  if (before.size === 0 || after.size === 0) {
    throw new Error("no hook types found: the SDK declares them in another form now, so update HOOK_TYPE");
  }
  const out = [];
  const unchanged = [];
  for (const name of [...before.keys()].filter((n) => !after.has(n)).sort()) out.push(`===== removed: ${name}`);
  for (const name of [...after.keys()].sort()) {
    if (!before.has(name)) {
      out.push(`===== added: ${name}`, ...after.get(name));
      continue;
    }
    const changes = lineDiff(before.get(name), after.get(name));
    if (changes.length > 0) out.push(`===== changed: ${name}`, ...changes);
    else unchanged.push(name);
  }
  out.push(`===== unchanged: ${unchanged.join(", ") || "none"}`);
  return out.join("\n");
}

async function get(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(DOWNLOAD_TIMEOUT_MS) });
  if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
  return response;
}

async function download(version) {
  const { dist } = await (await get(`${PACKAGE}/${version}`)).json();
  const tarball = Buffer.from(await (await get(dist.tarball)).arrayBuffer());
  const hash = `sha512-${createHash("sha512").update(tarball).digest("base64")}`;
  if (hash !== dist.integrity) throw new Error(`${dist.tarball} does not match the registry's hash`);
  const tar = spawnSync("tar", ["-xzOf", "-", TYPES_FILE], { input: tarball, maxBuffer: MAX_TYPES_BYTES });
  if (tar.status !== 0) throw new Error(`cannot read ${TYPES_FILE} of ${version}: ${tar.error ?? tar.stderr}`);
  return tar.stdout.toString("utf8");
}

async function main() {
  const [oldVersion, newVersion] = process.argv.slice(2).map(sdkVersion);
  if (!newVersion) throw new Error("usage: diff.mjs <old version> <new version>");
  console.log(report(await download(oldVersion), await download(newVersion)));
}

if (process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((error) => {
    console.error(`hook-types: ${error.message}`);
    process.exitCode = 1;
  });
}
