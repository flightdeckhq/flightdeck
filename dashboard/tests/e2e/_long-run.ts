/**
 * How ``tests/e2e-fixtures/seed_long_run.py``, the seeder that posts
 * thousands of events through ingestion, is started: by ``globalSetup``
 * for the long-run fixture, and by the spec that uses the Fleet page while
 * such a burst is stored.
 */
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");

/** The seeder's command, arguments and options for ``spawn`` and
 *  ``spawnSync``. */
export function longRunSeeder(
  args: readonly string[],
): [command: string, args: string[], options: { cwd: string; env: NodeJS.ProcessEnv }] {
  // The seeder posts through the fixtures module, which takes the
  // stack from the FLIGHTDECK_TEST_* variables. Every other
  // FLIGHTDECK_* variable is a sensor or plugin setting of the
  // developer's own shell and stays out of the child, except the
  // FLIGHTDECK_DEV_* that say where this checkout's dev stack is.
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (/^FLIGHTDECK_(?!TEST_|DEV_)/.test(key)) delete env[key];
  }
  const script = resolve(REPO_ROOT, "tests", "e2e-fixtures", "seed_long_run.py");
  return [process.env.PYTHON ?? "python3", [script, ...args], { cwd: REPO_ROOT, env }];
}
