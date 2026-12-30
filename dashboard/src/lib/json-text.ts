/** What stands for a value nested so deeply that neither String() nor
 *  JSON.stringify() has stack for it. */
const TOO_DEEP = "(nested too deeply to show)";

/** The spaces a level of indented JSON adds to each of its lines. */
const INDENT = 2;

/** The most spaces a value's JSON is indented with; past it the JSON is
 *  written on one line. Every line is indented by its depth, so a few
 *  kilobytes of nested brackets become a text of hundreds of megabytes, or
 *  one longer than a string can be, and somewhere past 3,000 levels
 *  JSON.stringify() has no stack for them in Chromium. 8 MiB of spaces is a
 *  value 2,000 levels deep, or 400,000 values ten levels deep: more than an
 *  event of ordinary shape holds (ingestion reads at most 1 MiB of one). */
export const MAX_INDENT_CHARS = 8 * 1024 * 1024;

/** Whether a JSON value can be written indented, with ``limit`` spaces at
 *  most. It is read level by level, so its depth costs no stack here
 *  either. */
export function canIndent(value: unknown, limit = MAX_INDENT_CHARS): boolean {
  let spaces = 0;
  let level: unknown[] = [value];
  for (let depth = 1; level.length > 0; depth++) {
    const next: unknown[] = [];
    for (const item of level) {
      if (item === null || typeof item !== "object") continue;
      const children = Object.values(item);
      // A line for each child, and one for the closing bracket.
      spaces += (children.length * depth + (depth - 1)) * INDENT;
      for (const child of children) next.push(child);
    }
    if (spaces > limit) return false;
    level = next;
  }
  return true;
}

/** A value's JSON on one line. */
export function compactJson(value: unknown): string {
  try {
    return JSON.stringify(value);
  } catch {
    return TOO_DEEP;
  }
}

/** A value's JSON, indented when it can be and else on one line; undefined
 *  for undefined, as JSON.stringify() gives. */
export function indentedJson(value: unknown): string | undefined {
  try {
    if (canIndent(value)) return JSON.stringify(value, null, INDENT);
  } catch {
    // No stack left for the indented form.
  }
  return compactJson(value);
}

function holdsObject(value: unknown): boolean {
  if (value === null || typeof value !== "object") return false;
  return !Array.isArray(value) || value.some(holdsObject);
}

/** Whether String() and React take a JSON value as it is: text, a number,
 *  true, false, null, or a list of these. Either can throw for an object,
 *  for a list that holds one, and for a list nested too deeply. */
export function isPlainValue(value: unknown): boolean {
  return value === null || typeof value !== "object" || (canIndent(value) && !holdsObject(value));
}

/** A client's value where a word or a sentence is expected (a role, a
 *  tool's name): what String() gives for a plain value, any other as its
 *  JSON. */
export function valueText(value: unknown): string {
  return isPlainValue(value) ? String(value) : compactJson(value);
}

/**
 * A JSON value that a client sent, as text: what String() gives, or its JSON
 * when String() cannot (an object whose own `toString` is not a function, or a
 * list that holds one). For the fields that take any JSON, where a value of
 * another type than the dashboard expects would otherwise make React or the
 * conversion throw and take the whole page down.
 */
export function jsonText(value: unknown): string {
  try {
    return String(value);
  } catch {
    return compactJson(value);
  }
}

/** Such a value as a number field shows it: what Number() gives, and NaN
 *  where Number() would throw. */
export function numberOf(value: unknown): number {
  return Number(typeof value === "object" ? jsonText(value) : value);
}
