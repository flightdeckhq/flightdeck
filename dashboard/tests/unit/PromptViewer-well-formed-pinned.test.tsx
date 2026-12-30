import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, waitFor } from "@testing-library/react";
import { PromptViewer } from "@/components/session/PromptViewer";
import type { EventContent } from "@/lib/types";
import { PROMPT_RECORDS, type PromptRecord } from "./fixtures/prompt-records";

// What a well-formed record of each provider shows, every byte of the
// Prompts tab's markup, in its Rendered view and with every box on its JSON
// view. fixtures/prompts-pinned-well-formed.json was captured from the
// viewer before it was guarded against values in unexpected shapes, so the
// guards cannot change what an ordinary record looks like. Set
// CAPTURE_PINNED_MARKUP=1 to write the file again from the component in
// place, only for a change meant to alter this markup, and check its diff.

const PINNED_FILE = resolve(__dirname, "fixtures/prompts-pinned-well-formed.json");
const CAPTURE = process.env.CAPTURE_PINNED_MARKUP === "1";

let stored: EventContent | null = null;

vi.mock("@/lib/api", () => ({
  fetchEventContent: vi.fn(() => Promise.resolve(stored)),
}));

async function markup(record: PromptRecord): Promise<{ rendered: string; json: string }> {
  stored = record.content;
  const { container, unmount } = render(
    <PromptViewer
      eventId={record.content.event_id}
      eventType={record.eventType}
      clientType={record.clientType}
      outputDimensions={record.outputDimensions}
    />,
  );
  await waitFor(() => expect(container.querySelector('[data-view="rendered"]')).not.toBeNull());
  const rendered = container.innerHTML;
  container.querySelectorAll('[data-testid$="-toggle"] button:last-child').forEach((button) => fireEvent.click(button));
  expect(container.querySelector('[data-view="rendered"]')).toBeNull();
  const json = container.innerHTML;
  unmount();
  return { rendered, json };
}

describe("PromptViewer: a well-formed record of each provider looks as it did", () => {
  const records: [string, PromptRecord][] = Object.entries(PROMPT_RECORDS);
  if (CAPTURE) {
    it("captures the markup", async () => {
      const captured: Record<string, { rendered: string; json: string }> = {};
      for (const [name, record] of records) captured[name] = await markup(record);
      writeFileSync(PINNED_FILE, `${JSON.stringify(captured, null, 2)}\n`);
    });
    return;
  }
  const expected = JSON.parse(readFileSync(PINNED_FILE, "utf8")) as Record<string, { rendered: string; json: string }>;
  it.each(records)("%s", async (name, record) => {
    expect(await markup(record)).toEqual(expected[name]);
  });
});
