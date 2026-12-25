// @vitest-environment node
/**
 * A browser run that names no stack uses the default address only when
 * this checkout started what serves there (tests/e2e/_stack.ts asks
 * scripts/dev-stack.sh check). Otherwise globalSetup stops the run
 * before anything is sent: the stack there may be the Flightdeck
 * someone works with.
 */
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:net";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { FullConfig } from "@playwright/test";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

let dir: string;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "default-stack-"));
  vi.resetModules();
  for (const name of Object.keys(process.env)) {
    if (/^FLIGHTDECK_(TEST|DEV)_/.test(name)) vi.stubEnv(name, undefined);
  }
  // An empty dev dir: no stack of this checkout, whatever runs here.
  vi.stubEnv("FLIGHTDECK_DEV_DIR", dir);
});
afterEach(() => {
  vi.unstubAllEnvs();
  rmSync(dir, { recursive: true, force: true });
});

describe("a default stack this checkout did not start", () => {
  let server: Server;
  let connections = 0;
  beforeEach(async () => {
    connections = 0;
    server = createServer((socket) => {
      connections += 1;
      socket.destroy();
    });
    await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
    vi.stubEnv("FLIGHTDECK_DEV_PORT", String((server.address() as AddressInfo).port));
  });
  afterEach(async () => {
    await new Promise((done) => server.close(done));
  });

  it("stops globalSetup before anything reaches the address", async () => {
    const { port } = server.address() as AddressInfo;
    const { default: globalSetup } = await import("../e2e/globalSetup");
    const config = { projects: [{ use: {} }] } as unknown as FullConfig;
    await expect(globalSetup(config)).rejects.toThrow(
      `http://localhost:${port}, was not started from this checkout`,
    );
    expect(connections).toBe(0);
  });

  it("leaves the specs no address and no container to fall back to", async () => {
    const stack = await import("../e2e/_stack");
    expect(stack.BASE_URL).toBe(stack.REFUSED_BASE_URL);
    expect(stack.POSTGRES_CONTAINER).toBe("");
    expect(stack.POSTGRES_DB).toBe("");
  });

  it("does not ask about a stack the caller names", async () => {
    vi.stubEnv("FLIGHTDECK_TEST_BASE_URL", "http://localhost:4410/");
    vi.stubEnv("FLIGHTDECK_TEST_DB", "flightdeck");
    vi.stubEnv("FLIGHTDECK_TEST_POSTGRES_CONTAINER", "fd2-postgres-1");
    const stack = await import("../e2e/_stack");
    expect(stack.STACK_CONFIGURATION_ERROR).toBeNull();
    expect(stack.BASE_URL).toBe("http://localhost:4410");
  });
});

describe("defaultStackState", () => {
  it("takes the settings the check prints", async () => {
    const script = join(dir, "check.sh");
    writeFileSync(
      script,
      '[ "$1" = check ] || exit 1\n' +
        "echo '# The running dev stack'\n" +
        "echo FLIGHTDECK_TEST_BASE_URL=http://localhost:4410\n" +
        "echo FLIGHTDECK_TEST_DB=flightdeck\n",
    );
    const { defaultStackState } = await import("../e2e/_stack");
    expect(defaultStackState(script)).toEqual({
      state: {
        FLIGHTDECK_TEST_BASE_URL: "http://localhost:4410",
        FLIGHTDECK_TEST_DB: "flightdeck",
      },
      refusal: null,
    });
  });

  it("refuses when the check cannot run", async () => {
    const { defaultStackState } = await import("../e2e/_stack");
    expect(defaultStackState(join(dir, "absent.sh")).refusal).toContain("absent.sh");
  });
});
