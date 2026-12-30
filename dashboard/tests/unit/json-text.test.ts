import { constants } from "node:buffer";
import { describe, expect, it } from "vitest";
import {
  MAX_INDENT_CHARS,
  canIndent,
  compactJson,
  indentedJson,
  isPlainValue,
  jsonText,
  numberOf,
  valueText,
} from "@/lib/json-text";

const NO_TEXT: unknown = JSON.parse('{"toString":"x","valueOf":"y"}');

/** More levels than any conversion has stack for. */
const DEPTH = 100_000;
let deep: unknown = NO_TEXT;
for (let i = 0; i < DEPTH; i++) deep = [deep];

/** A list of ``count`` values, each nested ``levels`` deep. */
function chains(count: number, levels: number): unknown[] {
  let chain: unknown = 1;
  for (let i = 0; i < levels; i++) chain = [chain];
  return Array.from({ length: count }, () => chain);
}

describe("jsonText", () => {
  it("is what String() gives", () => {
    for (const value of ["a", 1.5, true, null, undefined, ["a", 1], { a: 1 }]) {
      expect(jsonText(value)).toBe(String(value));
    }
  });

  it("is the value's JSON when String() cannot", () => {
    expect(jsonText(NO_TEXT)).toBe('{"toString":"x","valueOf":"y"}');
    expect(jsonText([1, NO_TEXT])).toBe('[1,{"toString":"x","valueOf":"y"}]');
  });

  it("says so when a value is nested too deeply for either", () => {
    expect(jsonText(deep)).toBe("(nested too deeply to show)");
  });
});

describe("numberOf", () => {
  it("is what Number() gives, and no number where Number() throws", () => {
    for (const value of ["3", 3, true, "x", [5], { a: 1 }, undefined]) {
      expect(numberOf(value)).toBe(Number(value));
    }
    expect(numberOf(NO_TEXT)).toBeNaN();
    expect(numberOf(deep)).toBeNaN();
  });
});

describe("canIndent", () => {
  /** The spaces JSON.stringify() indents a value with, counted in its text. */
  const spacesIn = (value: unknown) =>
    JSON.stringify(value, null, 2)
      .split("\n")
      .reduce((spaces, line) => spaces + line.length - line.trimStart().length, 0);

  it("counts the spaces JSON.stringify() indents a value with", () => {
    for (const value of [1, [1], { a: 1 }, { a: [1, { b: [null, " x\n  y"] }], c: 2 }, chains(3, 20)]) {
      const spaces = spacesIn(value);
      expect(canIndent(value, spaces)).toBe(true);
      expect(canIndent(value, spaces - 1)).toBe(false);
    }
  });

  it("has a limit well under the longest text there can be, which a value of little size can pass", () => {
    // The rest of the text, the value's own JSON (an event is at most 1 MiB)
    // and the markup that colours it, fits beside the indentation.
    expect(MAX_INDENT_CHARS * 8).toBeLessThan(constants.MAX_STRING_LENGTH);
    // The indentation alone of these is longer than any text, so
    // JSON.stringify() cannot but throw for them: the count says it, because
    // the engine writes half a gigabyte, for seconds, before it does.
    const value = chains(70, 2_000);
    expect(JSON.stringify(value).length).toBeLessThan(300_000);
    expect(canIndent(value, constants.MAX_STRING_LENGTH)).toBe(false);
    expect(canIndent(value)).toBe(false);
  });
});

describe("indentedJson", () => {
  it("is what JSON.stringify() gives with an indentation of two", () => {
    for (const value of [{ a: [1, { b: null }], c: {} }, [], "a", 1.5, true, null, undefined]) {
      expect(indentedJson(value)).toBe(JSON.stringify(value, null, 2));
    }
  });

  it("is one line for a value whose indentation would pass the limit", () => {
    const value = chains(1, 2_100);
    expect(canIndent(value)).toBe(false);
    expect(indentedJson(value)).toBe(JSON.stringify(value));
  });

  it("says so when a value is nested too deeply for one line as well", () => {
    expect(indentedJson(deep)).toBe("(nested too deeply to show)");
    expect(compactJson(deep)).toBe("(nested too deeply to show)");
  });

  it("indents a value of a megabyte that nests as events do", () => {
    const rows = Array.from({ length: 40_000 }, (_, i) => ({ id: i, tags: ["a", "b"] }));
    expect(canIndent({ response: { output: [{ content: rows }] } })).toBe(true);
  });
});

describe("valueText", () => {
  it("is what String() gives for a plain value", () => {
    for (const value of ["a", 1.5, true, null, [], ["a", 1], [["a"], null]]) {
      expect(isPlainValue(value)).toBe(true);
      expect(valueText(value)).toBe(String(value));
    }
  });

  it("is the JSON of an object, of a list that holds one and of a list nested too deeply", () => {
    for (const value of [{ a: 1 }, ["a", [{ a: 1 }]], NO_TEXT, [NO_TEXT]]) {
      expect(isPlainValue(value)).toBe(false);
      expect(valueText(value)).toBe(JSON.stringify(value));
    }
    expect(isPlainValue(deep)).toBe(false);
    expect(valueText(deep)).toBe("(nested too deeply to show)");
  });
});
