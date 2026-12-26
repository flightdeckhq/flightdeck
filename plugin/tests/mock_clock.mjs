/**
 * Mock `apis` of the clock until the test `t` ends, for the plugin and not
 * for Node's HTTP client, which takes its timers from the same place. The
 * mocked clearTimeout passes over a timer set before it. An earlier test's
 * connection that closes now would so leave its keep-alive timer running,
 * and Node 22 throws when that runs out after the connection was collected.
 */
export function mockClock(t, apis = ["setTimeout", "Date"]) {
  const { clearTimeout: clearReal } = globalThis;
  t.mock.timers.enable({ apis, now: Date.now() });
  const { clearTimeout: clearMocked } = globalThis;
  t.mock.method(globalThis, "clearTimeout", (timer) => {
    clearMocked(timer);
    clearReal(timer);
  });
}
