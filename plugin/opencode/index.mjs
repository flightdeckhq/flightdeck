// What OpenCode loads: one object for both of its majors (ARCHITECTURE.md,
// Plugin (OpenCode) > Loading).

import { guarded, openInstance } from "./instance.mjs";

/** OpenCode 2. Returns what OpenCode calls, and waits for, when it closes the folder. */
async function setup(ctx) {
  // OpenCode 1 calls this too, beside server(), with a context that has
  // neither events nor sessions.
  if (!ctx?.session) return undefined;
  const instance = await openInstance(ctx.location.directory);
  return instance ? guarded("closing", () => instance.close()) : undefined;
}

/** OpenCode 1. Returns its hooks. */
async function server(input) {
  const instance = await openInstance(input.directory);
  return instance ? { dispose: guarded("closing", () => instance.close()) } : {};
}

const startServer = guarded("starting", server);

export default {
  id: "flightdeck",
  setup: guarded("starting", setup),
  // OpenCode 1 reads the hooks off the answer, so there is always one.
  server: async (input) => (await startServer(input)) ?? {},
};
