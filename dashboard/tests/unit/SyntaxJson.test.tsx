import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { SyntaxJson, jsonTokens } from "@/components/ui/syntax-json";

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

/** A generator of numbers from 0 up to 1, the same ones on every run. */
function numbers(seed: number): () => number {
  let state = seed;
  return () => {
    state = (state * 1_664_525 + 1_013_904_223) % 2 ** 32;
    return state / 2 ** 32;
  };
}

/** The pieces of a value's JSON that have a colour, read from the value
 *  itself: every key, and every string, number and literal that is a key's
 *  value. */
function colouredPieces(value: unknown, isKeysValue = false): [string, string][] {
  if (Array.isArray(value)) return value.flatMap((item) => colouredPieces(item));
  if (value !== null && typeof value === "object") {
    return Object.entries(value).flatMap(([key, item]) => [["key", JSON.stringify(key)] as [string, string], ...colouredPieces(item, true)]);
  }
  if (!isKeysValue) return [];
  const kind = typeof value === "string" ? "string" : typeof value === "number" ? "number" : "literal";
  return [[kind, JSON.stringify(value)]];
}

const COLORS = { key: "rgb(1, 1, 1)", string: "rgb(2, 2, 2)", number: "rgb(3, 3, 3)", literal: "rgb(4, 4, 4)" };

describe("SyntaxJson: what has a colour is a key or a key's value, and nothing of the text is lost", () => {
  const drawn = (value: unknown) => {
    const { container, unmount } = render(<SyntaxJson data={value} colors={COLORS} />);
    const text = container.textContent;
    const pieces = Array.from(container.querySelectorAll("span"), (span) => [
      Object.entries(COLORS).find(([, colour]) => colour === span.style.color)?.[0],
      span.textContent,
    ]);
    unmount();
    return { text, pieces };
  };

  it.each<[string, unknown]>([
    ["a space before a colon at the start of a value", { "R&D": " : later", list: ["a & b", "\t : c", ' :"'] }],
    ["a space before a colon inside one", { said: 'he wrote "x" : y', list: ['"a" : 1', '"a"\n\t : "b"'] }],
    ["a key that holds an entity's characters", { "R&D": 1, "a<b": "c", "x>y": true, "it's": null, "&quot;": "&amp;" }],
    ["a value that holds them", { note: "it's <b>R&D</b>" }],
    ["a text that holds JSON, which has no keys", '{"a": 1, "b": null}'],
    ["a negative number and one with an exponent", { a: -3, b: 1e21, c: -1.5e-9 }],
  ])("%s", (_, value) => {
    expect(drawn(value)).toEqual({ text: JSON.stringify(value, null, 2), pieces: colouredPieces(value) });
  });

  it("any value made of the characters that JSON and HTML give a meaning", () => {
    const next = numbers(20_261_230);
    const pick = <T,>(items: readonly T[]): T => items[Math.floor(next() * items.length)]!;
    const PIECES = ['"', "\\", "&", "<", "'", ":", " ", " :", '":', '" :', "\n", "a", "1", ",", "&quot;", "\u2028"];
    const text = () => Array.from({ length: Math.floor(next() * 7) }, () => pick(PIECES)).join("");
    const value = (depth: number): unknown => {
      const kind = depth > 3 ? 0 : next();
      if (kind < 0.55) return pick([text, text, text, () => 12, () => -0.5, () => null, () => true])();
      const size = Math.floor(next() * 4);
      if (kind < 0.7) return Array.from({ length: size }, () => value(depth + 1));
      return Object.fromEntries(Array.from({ length: size }, () => [text(), value(depth + 1)]));
    };
    let keys = 0;
    for (let i = 0; i < 2_000; i++) {
      const sample = value(0);
      // Indented, and on one line, as a value nested too deeply for that is.
      for (const json of [JSON.stringify(sample, null, 2), JSON.stringify(sample)]) {
        const pieces = jsonTokens(json).map(({ kind, start, end }) => [kind, json.slice(start, end)]);
        expect(pieces, json).toEqual(colouredPieces(sample));
        keys += pieces.filter(([kind]) => kind === "key").length;
      }
    }
    expect(keys).toBeGreaterThan(3_000);
  });
});

describe("SyntaxJson reads a long text once", () => {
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

  /** What ``draw`` returns, and how many characters of ``text`` it asked for
   *  one by one on the way, which is how jsonTokens reads. */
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

  it.each<[string, (length: number) => unknown]>([
    ["a text that holds JSON", document],
    ["a JSON document", (length) => JSON.parse(document(length)) as unknown],
    ["quotation marks", (length) => '"'.repeat(length)],
    ["quotation marks before an entity", (length) => `${'"'.repeat(length)}&`],
    ["quotation marks and colons", (length) => '":'.repeat(length / 2)],
    ["quotation marks far apart", (length) => `"${" ".repeat(1_000)}`.repeat(Math.ceil(length / 1_001))],
    ["backslashes", (length) => "\\".repeat(length)],
  ])("%s", (_, build) => {
    for (const length of [1_000, MEGABYTE]) {
      const text = JSON.stringify(build(length), null, 2);
      expect(text.length).toBeGreaterThan(length * 0.9);
      const { read } = reading(text, () => jsonTokens(text));
      expect(read).toBeGreaterThan(text.length / 4);
      // A string's end is looked at again for the colon after it.
      expect(read).toBeLessThanOrEqual(text.length * 1.25);
    }
  });

  it("a megabyte of text that holds JSON is drawn whole", () => {
    const text = document(MEGABYTE);
    const markup = renderToStaticMarkup(<SyntaxJson data={text} wrap />);
    const holder = window.document.createElement("div");
    holder.innerHTML = markup;
    expect(holder.textContent === JSON.stringify(text)).toBe(true);
  });
});
