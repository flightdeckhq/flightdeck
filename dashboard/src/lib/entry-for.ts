/**
 * What a table holds for a name that a client sent, or undefined. Only the
 * table's own entries count: every plain object also has members such as
 * `constructor` and `__proto__`, and one of those handed to React as a label
 * or an icon takes the whole page down.
 */
export function entryFor<T>(table: Readonly<Record<string, T>>, name: string): T | undefined {
  return Object.hasOwn(table, name) ? table[name] : undefined;
}
