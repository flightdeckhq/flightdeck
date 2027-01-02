import { LIVE_BATCH_MS } from "./constants";

/** What the live stream brings a page, handed over in batches. */
export interface LiveBatches {
  /** A frame arrived. */
  receive: (frame: string) => void;
  /** Hand over what is waiting, and close. */
  end: () => void;
}

let flushOpen: (() => void) | null = null;

/**
 * Hand the frames of a live stream to ``apply`` in batches, in the order
 * they arrived and every one of them. The server sends a frame per stored
 * event, hundreds a second while a run is busy, and a page that rendered
 * for each would fall minutes behind.
 *
 * After a batch is applied and drawn the page has ``LIVE_BATCH_MS`` to
 * itself, or as long as the batch took when that is longer: on a slow
 * machine, or with a large fleet on screen, the stream takes at most half
 * of its time. What arrives meanwhile waits; a frame that arrives later is
 * handed over at once, so an event now and then does not wait at all.
 *
 * Whether the next batch is due is checked as a frame arrives, and a timer
 * covers only the last frames of a burst: a browser holds the timers of a
 * hidden tab back for up to a minute, and the frames would pile up behind
 * one.
 *
 * A page holds one live stream, so one set of batches is open at a time.
 */
export function openLiveBatches(apply: (frames: string[]) => void): LiveBatches {
  let waiting: string[] = [];
  let timer: number | undefined;
  let nextAt = Number.NEGATIVE_INFINITY;

  const flush = () => {
    window.clearTimeout(timer);
    timer = undefined;
    if (waiting.length === 0) return;
    const frames = waiting;
    waiting = [];
    const started = performance.now();
    nextAt = started + LIVE_BATCH_MS;
    apply(frames);
    // React draws what was applied in a microtask queued before this one.
    queueMicrotask(() => {
      const drawn = performance.now();
      nextAt = drawn + Math.max(LIVE_BATCH_MS, drawn - started);
    });
  };
  flushOpen = flush;

  return {
    receive: (frame) => {
      waiting.push(frame);
      const wait = nextAt - performance.now();
      if (wait <= 0) flush();
      else timer ??= window.setTimeout(flush, wait);
    },
    end: () => {
      flush();
      if (flushOpen === flush) flushOpen = null;
    },
  };
}

/**
 * Apply now what has arrived and is waiting for its batch. For a view that
 * is about to take an answer of the API: the answer may already count an
 * event that waits, which would be counted again when its batch comes. And
 * for a pause, which parts what arrived before it from what comes after.
 */
export function applyWaitingFrames(): void {
  flushOpen?.();
}
