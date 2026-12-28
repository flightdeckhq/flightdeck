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
    return JSON.stringify(value);
  }
}
