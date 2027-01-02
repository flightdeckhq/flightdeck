import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { applyWaitingFrames, openLiveBatches, type LiveBatches } from "@/lib/live-batch";
import { LIVE_BATCH_MS } from "@/lib/constants";

// The live stream's frames reach the page in batches: every frame, in the
// order it arrived, with at least LIVE_BATCH_MS between two batches.

let batches: string[][];
let live: LiveBatches;

beforeEach(() => {
  vi.useFakeTimers();
  batches = [];
  live = openLiveBatches((frames) => batches.push(frames));
});

afterEach(() => {
  live.end();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("openLiveBatches", () => {
  it("hands a frame over at once when none was handed over in the last interval", () => {
    live.receive("a");
    expect(batches).toEqual([["a"]]);
    vi.advanceTimersByTime(LIVE_BATCH_MS);
    live.receive("b");
    expect(batches).toEqual([["a"], ["b"]]);
  });

  it("hands the next frames over together when the interval ends", () => {
    live.receive("a");
    live.receive("b");
    vi.advanceTimersByTime(LIVE_BATCH_MS - 1);
    live.receive("c");
    expect(batches).toEqual([["a"]]);
    vi.advanceTimersByTime(1);
    expect(batches).toEqual([["a"], ["b", "c"]]);
    // Nothing waits, so nothing more comes.
    vi.advanceTimersByTime(10 * LIVE_BATCH_MS);
    expect(batches).toHaveLength(2);
  });

  it("keeps every frame of a burst, in order, at one batch per interval", () => {
    const frames = Array.from({ length: 3000 }, (_, i) => String(i));
    for (const frame of frames) {
      live.receive(frame);
      vi.advanceTimersByTime(1);
    }
    vi.advanceTimersByTime(LIVE_BATCH_MS);
    expect(batches.flat()).toEqual(frames);
    expect(batches.length).toBeLessThanOrEqual(1 + Math.ceil(frames.length / LIVE_BATCH_MS));
  });

  it("leaves a page that draws slowly as long again as a batch took it", async () => {
    const tookMs = 3 * LIVE_BATCH_MS;
    live.end();
    live = openLiveBatches((frames) => {
      batches.push(frames);
      // As React does: drawn in a microtask, once the batch is applied.
      queueMicrotask(() => vi.advanceTimersByTime(tookMs));
    });
    live.receive("a");
    await Promise.resolve();
    await Promise.resolve();
    live.receive("b");
    vi.advanceTimersByTime(tookMs - 1);
    expect(batches).toEqual([["a"]]);
    vi.advanceTimersByTime(1);
    expect(batches).toEqual([["a"], ["b"]]);
  });

  it("goes on while the browser holds the timers of a hidden tab back", () => {
    vi.spyOn(window, "setTimeout").mockReturnValue(1 as unknown as ReturnType<typeof setTimeout>);
    for (let i = 0; i < 3; i++) {
      live.receive(`${i}a`);
      live.receive(`${i}b`);
      vi.advanceTimersByTime(LIVE_BATCH_MS);
    }
    expect(batches).toEqual([["0a"], ["0b", "1a"], ["1b", "2a"]]);
  });

  it("hands over what is waiting when it ends, and then nothing more", () => {
    live.receive("a");
    live.receive("b");
    live.end();
    expect(batches).toEqual([["a"], ["b"]]);
    vi.advanceTimersByTime(LIVE_BATCH_MS);
    expect(batches).toHaveLength(2);
  });
});

describe("applyWaitingFrames", () => {
  it("hands over what is waiting now, and the interval starts anew", () => {
    live.receive("a");
    vi.advanceTimersByTime(LIVE_BATCH_MS / 2);
    live.receive("b");
    applyWaitingFrames();
    expect(batches).toEqual([["a"], ["b"]]);
    live.receive("c");
    vi.advanceTimersByTime(LIVE_BATCH_MS - 1);
    expect(batches).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(batches).toEqual([["a"], ["b"], ["c"]]);
  });

  it("does nothing with nothing waiting, and once the stream is closed", () => {
    applyWaitingFrames();
    live.end();
    applyWaitingFrames();
    expect(batches).toEqual([]);
  });

  it("reaches the stream of the page that took over from another", () => {
    const next: string[][] = [];
    const nextLive = openLiveBatches((frames) => next.push(frames));
    live.end();
    nextLive.receive("a");
    nextLive.receive("b");
    applyWaitingFrames();
    expect(next).toEqual([["a"], ["b"]]);
    nextLive.end();
  });
});
