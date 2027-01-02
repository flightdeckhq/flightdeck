/**
 * T225 — The Fleet page keeps up with a burst of events, and shows every
 * one of them.
 *
 * Fixture: an agent of this spec run's own with ten runs, which get two
 * thousand tool calls between them in seconds through ingestion
 * (tests/e2e-fixtures/seed_long_run.py). The worker stores hundreds of them
 * a second and announces each, so the page is sent as many messages.
 *
 * The page takes the messages in batches and draws once for each batch. So
 * it has the whole burst soon after the API has it, where a page that
 * draws for every message falls minutes behind; its feed has been redrawn
 * for the batches, not for the messages; its stream was never dropped; and
 * the agent's row has a mark for every event.
 *
 * The calls are dated half a second apart, the last a minute ago, so the
 * page shows them at 30m. However they are dated, they push every other
 * event out of the Live feed of every page that has the stream on, and hold
 * up what other specs have sent to the worker: this spec is in a project of
 * its own (playwright.config.ts), which runs when the others are done.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts); this one removes the flag.
 *
 * Theme-agnostic: test ids, roles and counts only.
 */
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import {
  DISABLE_KEEPALIVE_WS_STORAGE_KEY,
  FEED_MAX_EVENTS,
  LIVE_BATCH_MS,
} from "../../src/lib/constants";
import { bringSwimlaneRowIntoView, waitForFleetReady } from "./_fixtures";
import { deriveAgentId } from "./_identity";
import { longRunSeeder } from "./_long-run";
import { clearPrivateFixtures, PRIVATE_FIXTURE_HOSTS } from "./_private-fixtures";
import { API_URL } from "./_stack";

const CALLS = 2_000;
const RUNS = 10;
/** Every event of the burst: the calls, each run's start, and the last
 *  call, to which the seeder gives the name it is called with. */
const EVENTS = CALLS + RUNS + 1;

/** How long the worker may take to store the burst: it does 150 to 400 a
 *  second. */
const STORED_WITHIN_MS = 60_000;
/** How long after the API has the whole burst the page may take to have it
 *  too. It has it at the same moment on a fast machine, up to 13 s later with
 *  the browser's processor slowed six times, and 26 s later if the other
 *  theme's burst runs beside it then. A page that draws for every message was
 *  63 s behind at best, and had about half of the events after 80 s without
 *  any slowing. */
const KEEPS_UP_WITHIN_MS = 40_000;
/** The page redraws once a second by its own clock, which may take a row
 *  out of the feed. */
const PAGE_CLOCK_MS = 1_000;

/** Post the burst; resolves with its runs' ids once all of it is sent. */
function postBurst(agentName: string): Promise<string[]> {
  const [command, args, options] = longRunSeeder([
    "e2e-t225-last-call", String(CALLS),
    "--runs", String(RUNS),
    "--agent-name", agentName,
    "--host", PRIVATE_FIXTURE_HOSTS.t225,
  ]);
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, options);
    let out = "";
    let err = "";
    child.stdout.on("data", (chunk) => (out += chunk));
    child.stderr.on("data", (chunk) => (err += chunk));
    child.on("error", reject);
    child.on("close", (code) =>
      code === 0 ? resolve(out.trim().split("\n")) : reject(new Error(`seed_long_run.py exited ${code}: ${err}`)),
    );
  });
}

/** What the page's live stream brought of the agent, and how it fared. */
function watchStream(page: Page, agentName: string) {
  const seen = { events: new Set<string>(), sockets: 0, closed: 0 };
  page.on("websocket", (socket) => {
    if (!socket.url().includes("/api/v1/stream")) return;
    seen.sockets += 1;
    socket.on("close", () => (seen.closed += 1));
    socket.on("framereceived", ({ payload }) => {
      const update = JSON.parse(String(payload)) as {
        session?: { agent_name?: string };
        last_event?: { id: string };
      };
      if (update.session?.agent_name === agentName && update.last_event) seen.events.add(update.last_event.id);
    });
  });
  return seen;
}

/** How many of the agent's events the API has. */
async function storedEvents(request: APIRequestContext, agentName: string): Promise<number> {
  const agentId = deriveAgentId({
    agent_type: "production",
    client_type: "flightdeck_sensor",
    user: "e2e-runner",
    hostname: PRIVATE_FIXTURE_HOSTS.t225,
    agent_name: agentName,
  });
  const resp = await request.get(`${API_URL}/v1/events?from=1970-01-01T00:00:00Z&agent_id=${agentId}&limit=1`);
  return ((await resp.json()) as { total: number }).total;
}

/** Count how often the feed's rows change from now on. */
async function countFeedUpdates(page: Page): Promise<() => Promise<number>> {
  const counter = await page.getByTestId("feed-body").evaluateHandle((body) => {
    const count = { updates: 0 };
    new MutationObserver(() => (count.updates += 1)).observe(body, { childList: true, subtree: true });
    return count;
  });
  return () => counter.evaluate((count) => count.updates);
}

test.describe("T225 — the Fleet page through a burst of events", () => {
  let agentName: string;
  let burst: Promise<string[]> | undefined;

  test.afterEach(async ({ request }) => {
    if (!burst) return;
    const sessionIds = await burst;
    // Removed once the worker has stored it all: an event stored later
    // would bring its run back.
    await expect.poll(() => storedEvents(request, agentName), { timeout: STORED_WITHIN_MS }).toBe(EVENTS);
    clearPrivateFixtures({ only: sessionIds });
  });

  test("has every event soon after the API, redraws for batches and not for messages, and shows them all", async ({
    page,
    request,
  }, testInfo) => {
    agentName = `e2e-t225-${testInfo.project.name}-${randomUUID().slice(0, 8)}`;
    await page.addInitScript((key) => window.localStorage.removeItem(key), DISABLE_KEEPALIVE_WS_STORAGE_KEY);
    const stream = watchStream(page, agentName);
    let windowLoads = 0;
    page.on("request", (sent) => {
      if (sent.url().includes("/api/v1/events?")) windowLoads += 1;
    });
    await page.goto("/");
    await waitForFleetReady(page);
    // The page loads its window again when the stream opens, and from then
    // on the stream brings every event.
    await expect.poll(() => windowLoads).toBeGreaterThan(1);
    await page.getByRole("button", { name: "30m", exact: true }).click();

    const feedUpdates = await countFeedUpdates(page);
    const startedAt = performance.now();
    burst = postBurst(agentName);
    await expect.poll(() => storedEvents(request, agentName), { timeout: STORED_WITHIN_MS }).toBe(EVENTS);
    await expect.poll(() => stream.events.size, { timeout: KEEPS_UP_WITHIN_MS }).toBe(EVENTS);
    const tookMs = performance.now() - startedAt;

    // One update of the feed for each batch and for each tick of the page's
    // clock.
    expect(await feedUpdates()).toBeLessThanOrEqual(1 + tookMs / LIVE_BATCH_MS + tookMs / PAGE_CLOCK_MS);
    expect(stream).toMatchObject({ sockets: 1, closed: 0 });

    // The feed is full: it keeps the newest to arrive, whosever they are,
    // and hides the few MCP list calls among them.
    await expect.poll(() => page.getByTestId("feed-row").count()).toBeGreaterThan(0.9 * FEED_MAX_EVENTS);
    const row = await bringSwimlaneRowIntoView(page, agentName);
    await expect(row.locator("[data-event-id]")).toHaveCount(EVENTS);
  });
});
