import { describe, expect, it } from "vitest";
import { canIndent, compactJson, indentedJson, isPlainValue, jsonText, numberOf, valueText } from "@/lib/json-text";

const NO_TEXT: unknown = JSON.parse('{"toString":"x","valueOf":"y"}');

/** More levels than any conversion has stack for. */
const DEPTH = 100_000;
let deep: unknown = NO_TEXT;
for (let i = 0; i < DEPTH; i++) deep = [deep];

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

describe("indentedJson", () => {
  it("is what JSON.stringify() gives with an indentation of two", () => {
    for (const value of [{ a: [1, { b: null }], c: {} }, [], "a", 1.5, true, null, undefined]) {
      expect(indentedJson(value)).toBe(JSON.stringify(value, null, 2));
    }
  });

  it("is one line for a value whose indentation would be longer than a string can be", () => {
    let chain: unknown = 1;
    for (let i = 0; i < 1_000; i++) chain = [chain];
    const value = Array.from({ length: 700 }, () => chain);
    expect(() => JSON.stringify(value, null, 2)).toThrow(RangeError);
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
