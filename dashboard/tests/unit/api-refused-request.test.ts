import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ApiError,
  applyMCPPolicyTemplate,
  createAccessToken,
  createDirective,
  createFlavorMCPPolicy,
  createPolicy,
  deleteAccessToken,
  deleteFlavorMCPPolicy,
  deletePolicy,
  fetchAnalytics,
  fetchBulkEvents,
  fetchFlavorMCPPolicy,
  fetchSearch,
  listMCPPolicyAuditLog,
  refusalReason,
  renameAccessToken,
  resolveMCPPolicy,
  updateFlavorMCPPolicy,
  updateGlobalMCPPolicy,
  updatePolicy,
} from "@/lib/api";
import type { MCPPolicyMutation, PolicyRequest } from "@/lib/types";

// The API answers a request it refuses with {"error": "<reason>"}. The
// client keeps that reason as the message of the error it throws, so
// every form that shows the error shows the API's words.

const ID = "aaaaaaaa-0000-4000-8000-00000000000a";
const POLICY = { scope: "org", scope_value: "" } as PolicyRequest;
const MUTATION: MCPPolicyMutation = { mode: null, block_on_uncertainty: false, entries: [] };

const REQUESTS: [string, () => Promise<unknown>][] = [
  ["create a token policy", () => createPolicy(POLICY)],
  ["edit a token policy", () => updatePolicy(ID, POLICY)],
  ["delete a token policy", () => deletePolicy(ID)],
  ["create an access token", () => createAccessToken("ci")],
  ["rename an access token", () => renameAccessToken(ID, "ci")],
  ["delete an access token", () => deleteAccessToken(ID)],
  ["send a directive", () => createDirective({ action: "shutdown", session_id: ID })],
  ["edit the global MCP policy", () => updateGlobalMCPPolicy(MUTATION)],
  ["create a flavor's MCP policy", () => createFlavorMCPPolicy("research", MUTATION)],
  ["edit a flavor's MCP policy", () => updateFlavorMCPPolicy("research", MUTATION)],
  ["delete a flavor's MCP policy", () => deleteFlavorMCPPolicy("research")],
  ["apply an MCP policy template", () => applyMCPPolicyTemplate("research", "strict-baseline")],
  ["read a flavor's MCP policy", () => fetchFlavorMCPPolicy("research")],
  ["resolve an MCP server", () => resolveMCPPolicy({ server_url: "x", server_name: "x" })],
  ["filter the audit log", () => listMCPPolicyAuditLog("global", { from: "x" })],
  ["filter the events", () => fetchBulkEvents({ from: "x" })],
  ["search", () => fetchSearch("x")],
  ["chart a range", () => fetchAnalytics({ metric: "tokens", group_by: "flavor" })],
];

const originalFetch = globalThis.fetch;

function answer(status: number, body: string) {
  globalThis.fetch = vi.fn(() => Promise.resolve(new Response(body, { status }))) as unknown as typeof fetch;
}

async function failureOf(send: () => Promise<unknown>): Promise<ApiError> {
  const err = await send().catch((e: unknown) => e);
  expect(err).toBeInstanceOf(ApiError);
  return err as ApiError;
}

describe("a request the API refuses", () => {
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it.each(REQUESTS)("%s: the error carries the API's reason", async (_name, send) => {
    answer(400, JSON.stringify({ error: "name is required" }));
    const err = await failureOf(send);
    expect(err.status).toBe(400);
    expect(err.message).toBe("name is required");
  });

  it.each(REQUESTS)("%s: an answer with no reason names the status and the path", async (_name, send) => {
    answer(502, "<html>Bad Gateway</html>");
    expect((await failureOf(send)).message).toMatch(/^API 502: .*\/v1\//);
  });
});

describe("refusalReason", () => {
  it.each([
    ["a 400", new ApiError(400, "/v1/policies", "warn_at_pct must be 1-99"), "warn_at_pct must be 1-99"],
    ["a 500", new ApiError(500, "/v1/policies", "internal server error"), "Failed to save"],
    ["no answer", new TypeError("Failed to fetch"), "Failed to save"],
  ])("%s", (_name, err, shown) => {
    expect(refusalReason(err, "Failed to save")).toBe(shown);
  });
});
