// The environment every plugin test file starts from; imported before
// anything else. A hook reports to the server FLIGHTDECK_SERVER, or the
// plugin's saved options, name, so a suite run from a shell set up for real
// work would write into the developer's own Flightdeck. Those variables are
// removed, for this process and the hooks it starts, and a hook given no
// server gets one nothing listens on, in place of the plugin's default
// (localhost:4000, where the developer's Flightdeck listens). A test that
// needs a server starts one and names it.

/** An address nothing listens on. */
export const NO_SERVER = "http://127.0.0.1:1";

// The suite's own switch (live_claude.test.mjs), not a setting of the plugin.
const KEPT = "FLIGHTDECK_LIVE_CLAUDE";

for (const key of Object.keys(process.env)) {
  if (/^(FLIGHTDECK_|CLAUDE_PLUGIN_OPTION_)/i.test(key) && key !== KEPT) delete process.env[key];
}
process.env.FLIGHTDECK_SERVER = NO_SERVER;
