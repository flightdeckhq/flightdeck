const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Whether ``value`` is a whole UUID, the form of every run, agent and
 *  event id: 8-4-4-4-12 hex digits, in either case. */
export function isUuid(value: string): boolean {
  return UUID_RE.test(value);
}
