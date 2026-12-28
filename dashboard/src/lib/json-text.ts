/** What ``jsonText`` says of a value nested so deeply that neither String()
 *  nor JSON.stringify() has stack for it. */
const TOO_DEEP = "(nested too deeply to show)";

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
    try {
      return JSON.stringify(value);
    } catch {
      return TOO_DEEP;
    }
  }
}

/** Such a value as a number field shows it: what Number() gives, and NaN
 *  where Number() would throw. */
export function numberOf(value: unknown): number {
  return Number(typeof value === "object" ? jsonText(value) : value);
}
