// How Claude Code runs a hook command, for the tests that run the
// commands of hooks/hooks.json: `sh -c` on Linux and macOS, Git Bash on
// Windows, and PowerShell on Windows without Git Bash.
import { spawn } from "node:child_process";
import { accessSync, constants, mkdirSync, readFileSync, symlinkSync } from "node:fs";
import { delimiter, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { NO_SERVER } from "./clean_env.mjs";

export const WINDOWS = process.platform === "win32";
export const PLUGIN_ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");

/** Every command handler of hooks/hooks.json, with its event and matcher. */
export const HANDLERS = Object.entries(
  JSON.parse(readFileSync(join(PLUGIN_ROOT, "hooks", "hooks.json"), "utf8")).hooks,
).flatMap(([event, groups]) =>
  groups.flatMap(({ matcher, hooks }) => hooks.map((hook) => ({ event, matcher, ...hook }))),
);

function onPath(name) {
  for (const dir of (process.env.PATH || "").split(delimiter)) {
    const file = join(dir, WINDOWS ? `${name}.exe` : name);
    try {
      accessSync(file, constants.X_OK);
      return file;
    } catch {
      /* not in this directory */
    }
  }
  return null;
}

function existing(file) {
  try {
    accessSync(file, constants.X_OK);
    return file;
  } catch {
    return null;
  }
}

// On Windows the shells are named by their full paths: a bare `bash` can
// be WSL's launcher in System32.
const GIT_BIN = join(process.env.ProgramFiles || "C:\\Program Files", "Git", "bin");
const POWERSHELL_5 = join(
  process.env.SystemRoot || "C:\\Windows",
  "System32",
  "WindowsPowerShell",
  "v1.0",
  "powershell.exe",
);

/** The shells a hook command must work in; ``path`` is null for one that is not installed. */
export const SHELLS = [
  { name: "sh", kind: "posix", path: WINDOWS ? existing(join(GIT_BIN, "sh.exe")) : onPath("sh") },
  { name: "bash", kind: "posix", path: WINDOWS ? existing(join(GIT_BIN, "bash.exe")) : onPath("bash") },
  { name: "powershell", kind: "powershell", path: WINDOWS ? existing(POWERSHELL_5) : null },
  { name: "pwsh", kind: "powershell", path: onPath("pwsh") },
];

// The statements Claude Code 2.1.358 appends to a PowerShell hook
// command, read from the strings of its binary (their order is not
// documented): they carry the last command's failure into the exit
// status, and fail a hook made only of string constants. COMMAND_LENGTH
// stands for the length of the command they follow. Compare them with the
// new binary when the fixtures are recorded for a new Claude Code.
const POWERSHELL_SUFFIX = `
; if (-not $?) { if ($LASTEXITCODE -eq 2) { exit 2 } }
; if (-not $?) { exit 1 }
; $claudeNoVerdict = $false
; try { $claudeSeen = $false; $claudeOnlyStrings = $true; foreach ($claudeStatement in $MyInvocation.MyCommand.ScriptBlock.Ast.EndBlock.Statements) { if ($claudeStatement.Extent.StartOffset -lt COMMAND_LENGTH) { $claudeSeen = $true; $claudeElements = 0; foreach ($claudeElement in $claudeStatement.PipelineElements) { $claudeElements++; if ($claudeElement.PSTypeNames -notcontains 'System.Management.Automation.Language.CommandExpressionAst') { $claudeOnlyStrings = $false } elseif ($claudeElement.Expression.PSTypeNames -contains 'System.Management.Automation.Language.ExpandableStringExpressionAst') { foreach ($claudeNested in $claudeElement.Expression.NestedExpressions) { if ($claudeNested.PSTypeNames -contains 'System.Management.Automation.Language.SubExpressionAst') { $claudeOnlyStrings = $false } } } elseif ($claudeElement.Expression.PSTypeNames -notcontains 'System.Management.Automation.Language.StringConstantExpressionAst') { $claudeOnlyStrings = $false } }; if ($claudeElements -ne 1) { $claudeOnlyStrings = $false } } }; $claudeNoVerdict = $claudeSeen -and $claudeOnlyStrings } catch { }
; if ($claudeNoVerdict) { exit 1 }`;

/** The arguments that make ``shell`` run ``command`` as Claude Code runs it. */
function shellArgs(shell, command) {
  if (shell.kind === "posix") return ["-c", command];
  const rewritten = command.replaceAll("${CLAUDE_PLUGIN_ROOT}", "${env:CLAUDE_PLUGIN_ROOT}");
  return [
    "-NoProfile",
    "-NonInteractive",
    "-Command",
    rewritten + POWERSHELL_SUFFIX.replace("COMMAND_LENGTH", String(rewritten.length)),
  ];
}

/**
 * The environment of a hook process: this one's without any Claude Code,
 * Anthropic, Flightdeck or Node.js setting, plus ``extra``. PATH holds this Node.js and
 * the system directories only, so a hook that asks `claude` for its login
 * never runs the developer's own. ``binDir`` is a directory to put the
 * link to Node.js in.
 */
export function hookProcessEnv(binDir, extra = {}) {
  const env = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (/^(FLIGHTDECK_|CLAUDE|ANTHROPIC_|NODE_|PATH$)/i.test(key)) continue;
    env[key] = value;
  }
  if (WINDOWS) {
    const systemRoot = process.env.SystemRoot || "C:\\Windows";
    env.PATH = [dirname(process.execPath), join(systemRoot, "System32"), systemRoot].join(delimiter);
  } else {
    mkdirSync(binDir, { recursive: true });
    try {
      symlinkSync(process.execPath, join(binDir, "node"));
    } catch (err) {
      if (err.code !== "EEXIST") throw err;
    }
    env.PATH = [binDir, "/usr/bin", "/bin"].join(delimiter);
  }
  return { ...env, FLIGHTDECK_SERVER: NO_SERVER, ...extra };
}

/**
 * Run a hook command in ``shell`` with ``input`` on stdin. Resolves to
 * ``{status, stdout, stderr}``; ``status`` is null when the run was
 * killed after ``timeoutMs``.
 */
export function runHookCommand(shell, command, { env, input, cwd, timeoutMs = 60_000 }) {
  return new Promise((resolve, reject) => {
    const child = spawn(shell.path, shellArgs(shell, command), { cwd, env, timeout: timeoutMs, windowsHide: true });
    const out = { stdout: "", stderr: "" };
    for (const name of ["stdout", "stderr"]) {
      child[name].setEncoding("utf8");
      child[name].on("data", (chunk) => (out[name] += chunk));
    }
    // A command that does not read its input closes the pipe early.
    child.stdin.on("error", () => {});
    child.stdin.end(input);
    child.on("error", reject);
    child.on("close", (status) => resolve({ status, ...out }));
  });
}
