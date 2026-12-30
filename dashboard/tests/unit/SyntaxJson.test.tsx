import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { SyntaxJson, findJsonKeys } from "@/components/ui/syntax-json";

describe("SyntaxJson", () => {
  it("shows the value exactly, including $ patterns", () => {
    const { container } = render(<SyntaxJson data={{ price: "$$5", ref: "$&", n: 3 }} />);
    const text = container.textContent ?? "";
    expect(text).toContain('"price": "$$5"');
    expect(text).toContain('"ref": "$&"');
    expect(text).toContain('"n": 3');
  });

  it("escapes markup in values instead of rendering it", () => {
    const { container } = render(<SyntaxJson data={{ html: "<script>alert(1)</script>" }} />);
    expect(container.querySelector("script")).toBeNull();
    expect(container.textContent).toContain("<script>alert(1)</script>");
  });

  it("renders arrays, primitives and undefined", () => {
    expect(render(<SyntaxJson data={[1, "a"]} />).container.textContent).toContain('"a"');
    expect(render(<SyntaxJson data={"plain"} />).container.textContent).toBe('"plain"');
    expect(render(<SyntaxJson data={undefined} />).container.textContent).toBe("undefined");
  });

  it("scrolls sideways by default and wraps at the container's width with wrap", () => {
    const data = { long: "x".repeat(500) };
    const scroll = render(<SyntaxJson data={data} />).container.querySelector("pre")!;
    expect(scroll.className).toContain("whitespace-pre ");
    expect(scroll.className).toContain("overflow-x-auto");
    expect(scroll.dataset.wrap).toBeUndefined();
    const wrapped = render(<SyntaxJson data={data} wrap />).container.querySelector("pre")!;
    expect(wrapped.className).toContain("whitespace-pre-wrap");
    expect(wrapped.className).not.toContain("overflow-x-auto");
    expect(wrapped.style.overflowWrap).toBe("anywhere");
    expect(wrapped.dataset.wrap).toBe("true");
  });
});

/** JSON text as SyntaxJson escapes it. */
function escapedJson(value: unknown): string {
  return JSON.stringify(value, null, 2)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** What the keys of escaped JSON text are. Not for a long text: it reads a
 *  text once for each quotation mark in it. */
const KEY_PATTERN = /(&quot;(?:\\.|[^&\\])*?&quot;)\s*:/g;

/** A generator of numbers from 0 up to 1, the same ones on every run. */
function numbers(seed: number): () => number {
  let state = seed;
  return () => {
    state = (state * 1_664_525 + 1_013_904_223) % 2 ** 32;
    return state / 2 ** 32;
  };
}

describe("findJsonKeys", () => {
  it("finds what the pattern matches, in JSON made of the pieces that decide a match", () => {
    const next = numbers(20_261_230);
    const pick = <T,>(items: readonly T[]): T => items[Math.floor(next() * items.length)]!;
    const PIECES = ['"', "\\", "&", "<", "'", ":", " ", " :", '":', '" :', "\n", "a", "1", ",", "&quot;", "\u2028"];
    const text = () => Array.from({ length: Math.floor(next() * 7) }, () => pick(PIECES)).join("");
    const value = (depth: number): unknown => {
      const kind = depth > 3 ? 0 : next();
      if (kind < 0.55) return pick([text, text, text, () => 12, () => null, () => true])();
      const size = Math.floor(next() * 4);
      if (kind < 0.7) return Array.from({ length: size }, () => value(depth + 1));
      return Object.fromEntries(Array.from({ length: size }, () => [text(), value(depth + 1)]));
    };
    let keys = 0;
    for (let i = 0; i < 5_000; i++) {
      const escaped = escapedJson(value(0));
      const matches = Array.from(escaped.matchAll(KEY_PATTERN), (match) => ({
        start: match.index,
        end: match.index + match[1]!.length,
        next: match.index + match[0].length,
      }));
      expect(findJsonKeys(escaped).keys, escaped).toEqual(matches);
      keys += matches.length;
    }
    expect(keys).toBeGreaterThan(3_000);
  });

  /** A list of records as JSON text of at least ``length`` characters. */
  const document = (length: number) => {
    const rows: unknown[] = [];
    for (let size = 0; size < length; ) {
      const row = { id: rows.length, name: `row ${rows.length}`, active: true, tags: ["a", "b"], note: null };
      rows.push(row);
      size += JSON.stringify(row).length + 1;
    }
    return JSON.stringify(rows);
  };
  const MEGABYTE = 1_048_576;

  it.each<[string, (length: number) => unknown]>([
    ["a text that holds JSON", document],
    ["a JSON document", (length) => JSON.parse(document(length)) as unknown],
    ["quotation marks", (length) => '"'.repeat(length)],
    ["quotation marks before an entity", (length) => `${'"'.repeat(length)}&`],
    ["quotation marks and colons", (length) => '":'.repeat(length / 2)],
    ["quotation marks far apart", (length) => `"${" ".repeat(1_000)}`.repeat(Math.ceil(length / 1_001))],
    ["backslashes", (length) => "\\".repeat(length)],
  ])("reads no character of %s twice", (_, build) => {
    for (const length of [1_000, MEGABYTE]) {
      const escaped = escapedJson(build(length));
      expect(escaped.length).toBeGreaterThan(length * 0.9);
      expect(findJsonKeys(escaped).read).toBeLessThanOrEqual(escaped.length);
    }
  });

  /** What ``draw`` returns, and how many characters of ``text`` it asked for
   *  one by one on the way, which is how findJsonKeys reads. */
  function reading<T>(text: string, draw: () => T): { drawn: T; read: number } {
    const charCodeAt = String.prototype.charCodeAt;
    let read = 0;
    String.prototype.charCodeAt = function (this: string, index: number) {
      if (this.length === text.length) read++;
      return charCodeAt.call(this, index);
    };
    try {
      return { drawn: draw(), read };
    } finally {
      String.prototype.charCodeAt = charCodeAt;
    }
  }

  it("SyntaxJson draws a megabyte of text that holds JSON whole, and searches it once", () => {
    // The short text first: a component that searches in another way, or
    // over and over, fails on it at once, not after minutes on the megabyte.
    // Nothing in the texts has a colour of its own, so that what is left to
    // measure is the search.
    for (const length of [1_000, MEGABYTE]) {
      const text = JSON.stringify(Array.from({ length: Math.ceil(length / 32) }, () => ({ name: "row", tags: ["a", "b"] })));
      expect(text.length).toBeGreaterThan(length);
      const escaped = escapedJson(text);
      const { drawn, read } = reading(escaped, () => renderToStaticMarkup(<SyntaxJson data={text} wrap />));
      expect(drawn.endsWith(`>${escaped}</pre>`)).toBe(true);
      expect(read).toBeGreaterThan(escaped.length / 2);
      expect(read).toBeLessThanOrEqual(escaped.length);
    }
  });
});
