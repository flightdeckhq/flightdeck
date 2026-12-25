// Which program runs this hook. Other coding agents load plugins in
// Claude Code's format and set CLAUDE_PLUGIN_ROOT for them, but their
// payloads and transcripts are not Claude Code's: reported from here,
// their runs would be Claude Code sessions with no tokens and a guessed
// billing mode.

// The variables known hosts set to the plugin's directory beside
// CLAUDE_PLUGIN_ROOT. Any other name counts too (see foreignHost); these
// only have a host to name. Cursor is first because it alone gets an
// answer, which it must get when another host's variable matches as well.
const HOST_BY_VARIABLE = new Map([
  ["CURSOR_PLUGIN_ROOT", "Cursor"],
  ["COPILOT_PLUGIN_ROOT", "Copilot CLI"],
  ["DROID_PLUGIN_ROOT", "Factory Droid"],
  ["GROK_PLUGIN_ROOT", "Grok Build"],
  ["PLUGIN_ROOT", "Codex"],
]);

// Cursor's hooks can decide an action, and it is reported to take silence
// from one for a failure on Windows. An empty object decides nothing.
const CURSOR = { name: "Cursor", reply: "{}", warning: "" };

const silent = (name, warning = "") => ({ name, reply: "", warning });

/**
 * The names of the variables, other than Claude Code's and Flightdeck's
 * own, that hold exactly the value of CLAUDE_PLUGIN_ROOT, in upper case.
 * Names are compared without regard to case, as Windows does. A variable
 * with another value belongs to something else: an agent whose terminal
 * or hook Claude Code was started from, or the user.
 */
function aliasesOfPluginRoot(env) {
  const variables = Object.entries(env).map(([name, value]) => [name.toUpperCase(), value]);
  const root = variables.find(([name]) => name === "CLAUDE_PLUGIN_ROOT")?.[1];
  if (!root) return [];
  return variables
    .filter(([name, value]) => value === root && /^(?:.+_)?PLUGIN_ROOT$/.test(name) && !/^(?:CLAUDE|FLIGHTDECK)_/.test(name))
    .map(([name]) => name);
}

/**
 * The program running this hook when it is not Claude Code: its ``name``,
 * the ``reply`` to print for it ("" for nothing) and the ``warning`` to
 * log ("" for none). Null under Claude Code.
 *
 * Most hosts that load this plugin format set a second variable to the
 * plugin's directory: ``<NAME>_PLUGIN_ROOT``, or plain ``PLUGIN_ROOT`` for
 * Codex. So any such name counts, and the next host that sets one is
 * covered without a release. VS Code's Local harness sets none and passes
 * for Claude Code. An unknown name can also be the user's
 * (``claude --plugin-dir "$MY_PLUGIN_ROOT"``), which would silence a real
 * session, so it alone comes with a warning.
 */
export function foreignHost(hookEvent, env = process.env) {
  if (typeof hookEvent?.cursor_version === "string") return CURSOR;
  if (typeof hookEvent?.hookEventName === "string") return silent("Grok Build");
  const aliases = aliasesOfPluginRoot(env);
  if (aliases.length === 0) return null;
  for (const [variable, name] of HOST_BY_VARIABLE) {
    if (aliases.includes(variable)) return name === CURSOR.name ? CURSOR : silent(name);
  }
  return silent(aliases[0], `flightdeck: ${aliases[0]} says another program runs this plugin; nothing is recorded`);
}
