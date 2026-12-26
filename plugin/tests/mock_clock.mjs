/**
 * Mock `apis` of the clock until the test `t` ends, for the plugin but not
 * for Node's HTTP client, which uses the same global timers. The mocked
 * clearTimeout ignores a timer set before it, so a connection of an earlier
 * test that closes now would leave its keep-alive timer running, and Node 22
 * throws when that fires after the connection was collected.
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
