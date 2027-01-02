/**
 * T225 — The Fleet page answers the user while a burst of events streams
 * in, and misses none of them.
 *
 * Fixture: an agent of this spec run's own with ten runs, which get two
 * thousand tool calls between them in seconds through ingestion
 * (tests/e2e-fixtures/seed_long_run.py). The worker stores hundreds of them
 * a second and announces each, so the page is sent as many messages.
 *
 * While they arrive the spec filters the Live feed and clears the filter,
 * again and again, and opens and closes an event, and the page has to
 * answer each step within ANSWER_WITHIN_MS. The feed redraws for a batch
 * of messages, not for each. The stream is never dropped, and afterwards
 * the feed is at its cap and the agent's row has a mark for every event.
 *
 * The calls are dated over the last seventeen minutes, half a second
 * apart, which the page shows at 30m: they stay out of the one-minute
 * window in which other specs read the feed, and the runs are removed at
 * the end.
 *
 * The E2E projects switch the live stream off for every spec (the
 * keep-alive flag in playwright.config.ts); this one removes the flag.
 *
 * Theme-agnostic: test ids, roles and counts only.
 */
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { test, expect, type Page } from "@playwright/test";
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
 *  call, which the seeder names. */
const EVENTS = CALLS + RUNS + 1;
/** The last call's tool, which only this burst has. */
const lastCallOf = (agentName: string) => `${agentName}-last-call`;

/** How long the page may take to answer. A click waits for the render
 *  under way and then for its own, a few tenths of a second in all on a
 *  busy machine; a page that renders for every message takes ten seconds
 *  and more. Two seconds is where a page seems to have stopped. */
const ANSWER_WITHIN_MS = 2_000;
/** How long the worker may take to store the burst: it does 150 to 400 a
 *  second. */
const STORED_WITHIN_MS = 60_000;
/** The page redraws once a second by its own clock, which may take a row
 *  out of the feed. */
const PAGE_CLOCK_MS = 1_000;

/** Post the burst; resolves with its runs' ids once all of it is sent. */
function postBurst(agentName: string): Promise<string[]> {
  const [command, args, options] = longRunSeeder([
    lastCallOf(agentName), String(CALLS),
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
    const agentId = deriveAgentId({
      agent_type: "production",
      client_type: "flightdeck_sensor",
      user: "e2e-runner",
      hostname: PRIVATE_FIXTURE_HOSTS.t225,
      agent_name: agentName,
    });
    await expect
      .poll(async () => {
        const resp = await request.get(
          `${API_URL}/v1/events?from=1970-01-01T00:00:00Z&agent_id=${agentId}&limit=1`,
        );
        return ((await resp.json()) as { total: number }).total;
      }, { timeout: STORED_WITHIN_MS })
      .toBe(EVENTS);
    clearPrivateFixtures({ only: sessionIds });
  });

  test("answers within two seconds throughout, and shows every event", async ({ page }, testInfo) => {
    agentName = `e2e-t225-${testInfo.project.name}-${randomUUID().slice(0, 8)}`;
    await page.addInitScript((key) => window.localStorage.removeItem(key), DISABLE_KEEPALIVE_WS_STORAGE_KEY);
    const stream = watchStream(page, agentName);
    let windowLoads = 0;
    page.on("request", (request) => {
      if (request.url().includes("/api/v1/events?")) windowLoads += 1;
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
    await expect.poll(() => stream.events.size, { timeout: STORED_WITHIN_MS }).toBeGreaterThan(0);

    const answer = { timeout: ANSWER_WITHIN_MS };
    const filter = page.getByTestId("feed-filter-label");
    let filtered = 0;
    const filterAndClear = async () => {
      await page.getByTestId("filter-pill-Tools").click(answer);
      await expect(filter).toBeVisible(answer);
      await page.getByTestId("filter-pill-All").click(answer);
      await expect(filter).toBeHidden(answer);
      filtered += 1;
    };
    await filterAndClear();
    const detail = page.getByTestId("event-detail-drawer");
    await page.getByTestId("feed-row").first().click(answer);
    await expect(detail).toBeVisible(answer);
    await detail.getByRole("button", { name: "Close" }).click(answer);
    await expect(detail).toBeHidden(answer);
    while (stream.events.size < EVENTS && stream.closed === 0) await filterAndClear();
    const tookMs = performance.now() - startedAt;

    // One update of the feed for each batch, for each tick of the page's
    // clock and for each time the filter changed.
    expect(await feedUpdates()).toBeLessThanOrEqual(
      1 + tookMs / LIVE_BATCH_MS + tookMs / PAGE_CLOCK_MS + 2 * filtered,
    );
    expect(stream).toMatchObject({ sockets: 1, closed: 0 });

    await expect(page.getByTestId("feed-count")).toHaveText(`${FEED_MAX_EVENTS} events`);
    await expect(page.getByTestId("feed-row").filter({ hasText: lastCallOf(agentName) })).toHaveCount(1);
    const row = await bringSwimlaneRowIntoView(page, agentName);
    await expect(row.locator("[data-event-id]")).toHaveCount(EVENTS);
  });
});
