import { describe, expect, it } from "vitest";
import { jsonText, numberOf } from "@/lib/json-text";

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
