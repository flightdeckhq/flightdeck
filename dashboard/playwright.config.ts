import { defineConfig, devices } from "@playwright/test";
import {
  DISABLE_KEEPALIVE_WS_STORAGE_KEY,
  THEME_STORAGE_KEY,
} from "./src/lib/constants";
// The origin of the stack under test: this checkout's dev stack unless
// FLIGHTDECK_TEST_BASE_URL names another (tests/e2e/_stack.ts).
import { BASE_URL } from "./tests/e2e/_stack";

// Hardcoded access token. Every request
// (page navigations, XHRs, and fetches fired by the app) picks up
// this header so the dashboard reaches the gated /v1/* endpoints.
// Matches the dev-time ACCESS_TOKEN in src/lib/api.ts.
const ACCESS_TOKEN = "tok_dev";

// The dashboard renders in two themes -- neon-dark (default) and
// clean-light. Playwright projects map onto those themes by
// pre-setting the persisted theme in localStorage before each test,
// so a single spec file runs in both aesthetics without per-test
// branching. Project NAMES use the design labels (neon-dark /
// clean-light) for human readability; the localStorage VALUES must
// be ``dark`` / ``light`` because that's what useTheme accepts (see
// dashboard/src/hooks/useTheme.ts: getInitialTheme rejects any other
// value and falls to "dark"). Using the project names as values
// silently degrades clean-light into a second dark-theme run —
// Rule 40c.3 (theme coverage)
// requires the matrix to actually exercise both themes.
// ``THEME_STORAGE_KEY`` is imported from ``src/lib/constants.ts`` so
// the key the seeded localStorage entry lands at is the same key the
// app reads. A bare string here would silently desync if the
// constant ever changed — the prior incarnation of this config used
// a hardcoded ``"flightdeck-theme"`` literal, which is exactly the
// drift surface the import closes.
const THEME_DARK = "dark";
const THEME_LIGHT = "light";

/** What T225 may take: a minute for the worker to store its burst, forty
 *  seconds for the page to have it, and the page's load and the last checks.
 *  A run takes about ten seconds; the rest is for a slow runner. */
const BURST_TIMEOUT_MS = 120_000;

// Keep-alive WS disable flag for E2E. When set to "1", the
// dashboard's useFleet hook skips its WebSocket subscription so
// periodic fixture-refresh events from the test harness's
// keep-alive watchdog (globalSetup spawns it; every 30 s the
// watchdog re-seeds active-role sessions) cannot perturb
// IntersectionObserver virtualization or sidebar pagination
// while a spec polls for an assertion. The flag lives in
// localStorage so it bootstraps before the first render of every
// page navigation under E2E. The key constant is imported from
// ``src/lib/constants.ts`` so Node-side (this file) and browser-
// side (runtime-config.ts) share one source of truth.

export default defineConfig({
  testDir: "./tests/e2e",
  fullyParallel: true,
  // Cap workers at 4 to stabilise the suite under WSL + Docker
  // load. The keep-alive watchdog (globalSetup) mutates the
  // ``sessions`` table every 30 s; with workers = logical-CPU
  // count (8-16 on modern dev boxes) the concurrent REST fetches
  // race that mutation often enough to flake row-presence
  // assertions even with the dashboard WS subscription disabled.
  // 4 workers preserves meaningful parallelism while keeping the
  // contention below the threshold where tests trip on the
  // watchdog's UPDATE cadence.
  workers: process.env.CI ? 2 : 4,
  // Rule 40c.1 (E2E stability). One retry on CI is a tolerance
  // buffer for genuine infrastructure blips (stack boot, NATS
  // reconnect, WSL disk flush). Zero locally so flakes surface on
  // the first run and get fixed, not hidden behind a retry window.
  retries: process.env.CI ? 1 : 0,
  // 30 s per test default; specs that need more (slow seed races,
  // large-data renders) override via test.setTimeout() inline.
  timeout: 30_000,
  // "list" for human-readable output. Locally "html" writes the report
  // (open:'never' so Playwright doesn't try to spawn a browser). On CI
  // the suite runs in shards, one job each, so every shard writes a
  // "blob" report instead and the E2E job merges them into one HTML
  // report.
  reporter: process.env.CI
    ? [["list"], ["blob"]]
    : [
        ["list"],
        ["html", { outputFolder: "playwright-report", open: "never" }],
      ],
  // Global setup seeds the canonical E2E fixtures via
  // tests/e2e-fixtures/seed.py before any project starts. The script
  // seeds canonical sessions on first run and re-emits live-window
  // events for active roles (mcp-active, fresh-active, error-active,
  // policy-active) on every invocation so time-window assertions land.
  // String path rather than require.resolve — dashboard/package.json
  // is "type": "module", so CommonJS require is not in scope.
  // Playwright resolves the path relative to this config file.
  globalSetup: "./tests/e2e/globalSetup.ts",
  // globalTeardown stops the keep-alive watchdog globalSetup spawns —
  // see globalSetup.ts for rationale. Without teardown the bash loop
  // outlives the runner and leaks across consecutive ``npm run
  // test:e2e`` invocations on local dev boxes.
  globalTeardown: "./tests/e2e/globalTeardown.ts",
  use: {
    baseURL: BASE_URL,
    // Auth-gated /v1/* endpoints need the bearer token on every
    // request the browser issues. Page navigations and XHRs both
    // pick this up; WebSocket upgrades use the ?token= query
    // parameter set by the app code (useFleet.ts).
    extraHTTPHeaders: {
      Authorization: `Bearer ${ACCESS_TOKEN}`,
    },
    trace: "retain-on-failure",
    // Screenshot on failure feeds the debugging path documented in
    // tests/e2e/README.md. Successful runs skip the capture so CI
    // artifact bundles stay small.
    screenshot: "only-on-failure",
  },
  projects: [
    // Fleet-read tests run under both themes. T11 is excluded because
    // it mutates fleet-wide state via POST /v1/admin/reconcile-agents
    // and the resulting websocket broadcast invalidates concurrently-
    // running read tests' in-flight assertions. The admin-ops-*
    // projects below re-run under both themes AFTER these complete,
    // via project ``dependencies``.
    {
      name: "neon-dark",
      testIgnore: /T(11|225)-.*\.spec\.ts/,
      teardown: "burst-neon-dark",
      use: {
        ...devices["Desktop Chrome"],
        channel: "chromium",
        storageState: {
          cookies: [],
          origins: [
            {
              origin: BASE_URL,
              localStorage: [
                { name: THEME_STORAGE_KEY, value: THEME_DARK },
                { name: DISABLE_KEEPALIVE_WS_STORAGE_KEY, value: "1" },
              ],
            },
          ],
        },
      },
    },
    {
      name: "clean-light",
      testIgnore: /T(11|225)-.*\.spec\.ts/,
      teardown: "burst-clean-light",
      use: {
        ...devices["Desktop Chrome"],
        channel: "chromium",
        storageState: {
          cookies: [],
          origins: [
            {
              origin: BASE_URL,
              localStorage: [
                { name: THEME_STORAGE_KEY, value: THEME_LIGHT },
                { name: DISABLE_KEEPALIVE_WS_STORAGE_KEY, value: "1" },
              ],
            },
          ],
        },
      },
    },
    // Admin-ops tests (currently only T11). Mutate fleet-wide state
    // and must run serially after the read tests have completed so
    // the reconcile's websocket broadcast doesn't race T1/T2/T5/T7/
    // T9's Fleet renderings. Project dependencies handle the
    // sequencing.
    //
    // The two admin-ops-* projects must ALSO be serial relative to
    // each other because both instances of T11 would otherwise run
    // reconcile in parallel and one's call corrects the drift the
    // other just created — leaving the second instance to observe
    // ``agents_updated=0`` and fail. The chain:
    //
    //   neon-dark + clean-light       (parallel)
    //     ↓
    //   admin-ops-neon-dark           (waits for both above)
    //     ↓
    //   admin-ops-clean-light         (waits for admin-ops-neon-dark)
    {
      name: "admin-ops-neon-dark",
      testMatch: /T11-.*\.spec\.ts/,
      dependencies: ["neon-dark", "clean-light"],
      use: {
        ...devices["Desktop Chrome"],
        channel: "chromium",
        storageState: {
          cookies: [],
          origins: [
            {
              origin: BASE_URL,
              localStorage: [
                { name: THEME_STORAGE_KEY, value: THEME_DARK },
                { name: DISABLE_KEEPALIVE_WS_STORAGE_KEY, value: "1" },
              ],
            },
          ],
        },
      },
    },
    {
      name: "admin-ops-clean-light",
      testMatch: /T11-.*\.spec\.ts/,
      dependencies: ["admin-ops-neon-dark"],
      use: {
        ...devices["Desktop Chrome"],
        channel: "chromium",
        storageState: {
          cookies: [],
          origins: [
            {
              origin: BASE_URL,
              localStorage: [
                { name: THEME_STORAGE_KEY, value: THEME_LIGHT },
                { name: DISABLE_KEEPALIVE_WS_STORAGE_KEY, value: "1" },
              ],
            },
          ],
        },
      },
    },
    // T225 posts a burst of two thousand events. They push every other
    // event out of the live feed of every page that has the stream on, and
    // hold up what other specs have sent to the worker, so T225 runs when
    // the other specs of the run are done. It is the theme projects'
    // ``teardown`` and does not name them as ``dependencies``, as T11
    // does: a project that another one depends on is not split between
    // shards, so one or two of CI's four would run the whole suite, or two
    // of them one theme's half each, and the others nothing. A teardown
    // project runs at the end of every shard that ran tests of its theme.
    // It also runs after a run of a few named specs; ``--no-deps`` leaves
    // it out.
    {
      name: "burst-neon-dark",
      testMatch: /T225-.*\.spec\.ts/,
      timeout: BURST_TIMEOUT_MS,
      use: {
        ...devices["Desktop Chrome"],
        channel: "chromium",
        storageState: {
          cookies: [],
          origins: [
            {
              origin: BASE_URL,
              localStorage: [
                { name: THEME_STORAGE_KEY, value: THEME_DARK },
                { name: DISABLE_KEEPALIVE_WS_STORAGE_KEY, value: "1" },
              ],
            },
          ],
        },
      },
    },
    {
      name: "burst-clean-light",
      testMatch: /T225-.*\.spec\.ts/,
      timeout: BURST_TIMEOUT_MS,
      use: {
        ...devices["Desktop Chrome"],
        channel: "chromium",
        storageState: {
          cookies: [],
          origins: [
            {
              origin: BASE_URL,
              localStorage: [
                { name: THEME_STORAGE_KEY, value: THEME_LIGHT },
                { name: DISABLE_KEEPALIVE_WS_STORAGE_KEY, value: "1" },
              ],
            },
          ],
        },
      },
    },
  ],
});
