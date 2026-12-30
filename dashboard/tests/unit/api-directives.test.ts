import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ApiError,
  DIRECTIVE_COUNT_HEADER,
  createDirective,
  fetchCustomDirectives,
  triggerCustomDirective,
} from "@/lib/api";

// POST /v1/directives answers with the last directive row it created
// and, in X-Directive-Count, how many it created: the number of runs a
// stop or a custom directive addressed to an agent reached. A rejection
// carries the API's reason, which the Fleet and run-drawer controls
// show the operator.

const originalFetch = globalThis.fetch;

const ROW = {
  id: "dir-1",
  session_id: "s-3",
  flavor: null,
  action: "shutdown",
  reason: "manual_fleet_kill",
  degrade_to: null,
  grace_period_ms: 5000,
  issued_by: "dashboard",
  issued_at: "2026-11-02T08:00:00Z",
  delivered_at: null,
};

function answer(status: number, body: unknown, headers: Record<string, string> = {}) {
  const spy = vi.fn().mockResolvedValue(
    new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json", ...headers },
    }),
  );
  globalThis.fetch = spy as unknown as typeof fetch;
  return spy;
}

describe("createDirective", () => {
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it("sends the agent-scoped stop and returns the row with the API's count", async () => {
    const spy = answer(201, ROW, { [DIRECTIVE_COUNT_HEADER]: "3" });
    const created = await createDirective({
      action: "shutdown",
      agent_id: "aaaaaaaa-0000-4000-8000-00000000000a",
      reason: "manual_fleet_kill",
      grace_period_ms: 5000,
    });
    expect(created).toEqual({ directive: ROW, count: 3 });
    const [url, init] = spy.mock.calls[0]!;
    expect(String(url)).toMatch(/\/v1\/directives$/);
    expect((init as RequestInit).method).toBe("POST");
    expect(JSON.parse(String((init as RequestInit).body))).toEqual({
      action: "shutdown",
      agent_id: "aaaaaaaa-0000-4000-8000-00000000000a",
      reason: "manual_fleet_kill",
      grace_period_ms: 5000,
    });
  });

  it("reports no count when the header is missing or not a count", async () => {
    answer(201, ROW);
    expect((await createDirective({ action: "shutdown", session_id: "s-1" })).count).toBeNull();
    answer(201, ROW, { [DIRECTIVE_COUNT_HEADER]: "many" });
    expect((await createDirective({ action: "shutdown", session_id: "s-1" })).count).toBeNull();
  });

  it("throws the API's reason on a rejection", async () => {
    answer(404, { error: "no live session of this agent can take this directive" });
    const err = await createDirective({
      action: "shutdown",
      agent_id: "aaaaaaaa-0000-4000-8000-00000000000a",
    }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(404);
    expect((err as ApiError).message).toBe(
      "no live session of this agent can take this directive",
    );
  });
});

describe("triggerCustomDirective", () => {
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it("returns the count for a directive addressed to an agent", async () => {
    const spy = answer(201, { ...ROW, action: "custom" }, { [DIRECTIVE_COUNT_HEADER]: "2" });
    const created = await triggerCustomDirective({
      action: "custom",
      directive_name: "rotate",
      fingerprint: "fp-rotate",
      agent_id: "aaaaaaaa-0000-4000-8000-00000000000a",
      flavor: "research-agent",
    });
    expect(created.count).toBe(2);
    expect(JSON.parse(String((spy.mock.calls[0]![1] as RequestInit).body))).toMatchObject({
      agent_id: "aaaaaaaa-0000-4000-8000-00000000000a",
      flavor: "research-agent",
    });
  });

  it("throws the API's reason on a rejection", async () => {
    answer(422, { error: "unknown directive fingerprint" });
    await expect(
      triggerCustomDirective({
        action: "custom",
        directive_name: "ghost",
        fingerprint: "fp-ghost",
        session_id: "s-1",
      }),
    ).rejects.toThrow("unknown directive fingerprint");
  });
});

describe("a directive whose run or agent has no id", () => {
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  const custom = { action: "custom", directive_name: "d", fingerprint: "f", flavor: "research" } as const;

  it.each([
    ["an empty session_id", () => triggerCustomDirective({ ...custom, session_id: "" })],
    ["an undefined session_id", () => triggerCustomDirective({ ...custom, session_id: undefined })],
    ["an empty agent_id", () => triggerCustomDirective({ ...custom, agent_id: "" })],
    ["a stop with an empty session_id", () => createDirective({ action: "shutdown", session_id: "" })],
    ["a stop with an empty agent_id", () => createDirective({ action: "shutdown", agent_id: "" })],
  ])("%s is refused before any request", async (_name, send) => {
    const spy = answer(201, ROW);
    await expect(send()).rejects.toThrow("The directive was not sent");
    expect(spy).not.toHaveBeenCalled();
  });

  it("a send to a flavor, which names neither, goes out", async () => {
    const spy = answer(201, ROW);
    await triggerCustomDirective(custom);
    expect(spy).toHaveBeenCalledTimes(1);
  });
});

// Registration takes ``parameters`` as any JSON and the API returns it as it
// was registered; the forms loop over it and show its texts.
describe("fetchCustomDirectives", () => {
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  const parametersOf = async (parameters: unknown) => {
    answer(200, { directives: [{ id: "cd-1", name: "d", parameters }] });
    return (await fetchCustomDirectives())[0]!.parameters;
  };

  it.each([null, "x", 7, {}, [null, "x", 7]])("reads parameters registered as %j as none", async (parameters) => {
    expect(await parametersOf(parameters)).toEqual([]);
  });

  it("makes each text of a parameter one, and keeps its default as registered", async () => {
    const noText = JSON.parse('{"toString":"x"}') as unknown;
    expect(
      await parametersOf([
        { name: noText, type: "string", description: { a: 1 }, options: ["a", 2, "", noText], default: noText },
        { name: "level", type: "integer", required: true, default: 3 },
        { name: "odd", type: noText },
      ]),
    ).toEqual([
      { name: '{"toString":"x"}', type: "string", description: "[object Object]", options: ["a", "2", '{"toString":"x"}'], default: noText },
      { name: "level", type: "integer", description: "", options: [], required: true, default: 3 },
      { name: "odd", type: '{"toString":"x"}', description: "", options: [] },
    ]);
  });
});
