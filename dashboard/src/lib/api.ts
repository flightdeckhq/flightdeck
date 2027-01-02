import type {
  FleetResponse,
  AgentFamiliesResponse,
  AgentSummaryBucket,
  AgentSummaryPeriod,
  AgentSummaryResponse,
  SessionDetail,
  SessionState,
  Policy,
  PolicyRequest,
  PricedModel,
  DirectiveRequest,
  CustomDirectiveRequest,
  Directive,
  DirectiveCreated,
  AnalyticsParams,
  AnalyticsResponse,
  EventContent,
  EventFacets,
  SearchResults,
  CustomDirective,
  AgentEvent,
  SessionsResponse,
  AccessToken,
  CreatedAccessToken,
  MCPPolicy,
  MCPPolicyAuditLog,
  MCPPolicyMetrics,
  MCPPolicyMutation,
  MCPPolicyResolveResult,
  MCPPolicyTemplate,
} from "./types";
import { withFormParameters } from "./directives";
import { getAccessTokenSync } from "./runtime-config";

const BASE = import.meta.env.VITE_API_BASE_URL || "/api";

// All authenticated request paths read the active access token from
// the in-memory value via getAccessTokenSync(). main.tsx awaits
// ensureAccessToken() before rendering App, so by the time any
// component calls these helpers a token is guaranteed to be present.
// The token is never persisted (memory-only, security hardening); if
// it is somehow empty after bootstrap every request lands as
// "Bearer " and the API returns 401 — surfaces visibly rather than
// failing silently.

/** Sync read of the active bearer for the WebSocket query-string
 *  variant (browsers cannot attach Authorization on the WS upgrade).
 *  The value resolves at call time from the in-memory token. */
export function wsAccessTokenQuery(): string {
  return `token=${encodeURIComponent(getAccessTokenSync() ?? "")}`;
}

function authHeaders(init?: HeadersInit): Headers {
  const h = new Headers(init);
  if (!h.has("Authorization")) {
    h.set("Authorization", `Bearer ${getAccessTokenSync() ?? ""}`);
  }
  return h;
}

// Default request timeout for every apiFetch call. 30 s matches
// browser fetch convention and is generous enough for the dashboard's
// largest-result paths (bulk events for a long session, full sessions
// list); none of the call sites is SSE / streaming. Callers passing
// their own AbortSignal still race the timeout — whichever fires
// first wins.
const REQUEST_TIMEOUT_MS = 30_000;

// apiFetch is the single fetch wrapper used by every call site in
// this module. Callers pass the same options they would to the
// global fetch; the wrapper injects the Authorization header
// and resolves the base URL. Keep all /api/* fetches routed through
// here so token rotation is a one-line change.
//
// Timeout: every request is bounded by REQUEST_TIMEOUT_MS via
// AbortSignal.timeout, raced with any caller-provided signal so a
// dead API server can never hang a tab. AbortSignal.any combines
// the two; without a caller signal the timeout signal is used
// directly.
export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const timeoutSignal = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
  const signal = init.signal
    ? AbortSignal.any([init.signal, timeoutSignal])
    : timeoutSignal;
  return fetch(`${BASE}${path}`, {
    ...init,
    headers: authHeaders(init.headers),
    signal,
  });
}

/** Subclass of Error that carries the HTTP status code so call
 *  sites can distinguish 401 / 403 / 404 / 5xx without parsing the
 *  message. Surfaces in MCP Protection Policy admin views render
 *  403 as actionable copy ("Admin token required") rather than a
 *  generic "API 403" message. */
export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly path: string,
    message?: string,
  ) {
    super(message ?? `API ${status}: ${path}`);
    this.name = "ApiError";
  }
}

// apiErrorFromBody builds the ApiError for a request the API refused or
// failed. Its message is the API's own reason (the ``error`` field of its
// JSON body), which for a 400 names the field or the rule that failed
// validation and for a directive says why no run could take it.
async function apiErrorFromBody(res: Response, path: string): Promise<ApiError> {
  const body = (await res.json().catch(() => null)) as { error?: string } | null;
  return new ApiError(res.status, path, body?.error);
}

/** What a form or an action with a failure sentence of its own shows for
 *  a failed request: the API's reason when it refused what the user sent
 *  (400), ``fallback`` for every other failure. */
export function refusalReason(err: unknown, fallback: string): string {
  return err instanceof ApiError && err.status === 400 ? err.message : fallback;
}

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await apiFetch(path, init);
  if (!res.ok) {
    throw await apiErrorFromBody(res, path);
  }
  return res.json() as Promise<T>;
}

export function fetchFleet(page = 1, perPage = 50, agentType?: string): Promise<FleetResponse> {
  let url = `/v1/fleet?page=${page}&per_page=${perPage}`;
  if (agentType) url += `&agent_type=${agentType}`;
  return fetchJson<FleetResponse>(url);
}

/** What GET /v1/agents/families is asked: ``filters`` by parameter name. */
export interface AgentFamiliesParams {
  filters?: Record<string, string[]>;
  agentIds?: string[];
  q?: string;
  sort?: string;
  order?: "asc" | "desc";
  limit?: number;
  offset?: number;
}

/** A page of the fleet's agents in families: the Agents page's listing. */
export function fetchAgentFamilies(
  params: AgentFamiliesParams,
  signal?: AbortSignal,
): Promise<AgentFamiliesResponse> {
  const sp = new URLSearchParams();
  for (const id of params.agentIds ?? []) sp.append("agent_id", id);
  for (const [name, values] of Object.entries(params.filters ?? {})) {
    for (const v of values) sp.append(name, v);
  }
  if (params.q) sp.set("q", params.q);
  if (params.sort) sp.set("sort", params.sort);
  if (params.order) sp.set("order", params.order);
  if (params.limit !== undefined) sp.set("limit", String(params.limit));
  if (params.offset) sp.set("offset", String(params.offset));
  return fetchJson<AgentFamiliesResponse>(`/v1/agents/families?${sp.toString()}`, { signal });
}

/** Minimal projection of /v1/agents needed for the search palette's
 *  recent-agents empty state. client_type + state let the empty-state
 *  RecentAgents list reuse the same AgentRow identity primitives the
 *  populated results render (ClaudeCodeLogo, ClientTypePill, state
 *  chip). The endpoint returns many more fields; we declare only
 *  what the UI consumes. ``""`` is the wire shape for "no rolled-up
 *  state" (agent with no sessions yet). */
export interface RecentAgent {
  agent_id: string;
  agent_name: string;
  agent_type: string;
  client_type: string;
  state: SessionState | "";
  last_seen_at: string;
  /** The latest session's ``context.telemetry`` (``"otlp"`` for an
   *  agent reported over OpenTelemetry). */
  telemetry?: string | null;
}

interface RecentAgentsResponse {
  agents: RecentAgent[];
}

/** Fetches the 5 most-recently-seen agents — drives the search
 *  palette's empty state (replaces the "Type at least 2 characters"
 *  hint with a jump-to list). Reuses the existing /v1/agents
 *  listing endpoint with sort+limit; no new endpoint. */
export function fetchRecentAgents(signal?: AbortSignal): Promise<RecentAgentsResponse> {
  return fetchJson<RecentAgentsResponse>(
    "/v1/agents?sort=last_seen_at&order=desc&limit=5",
    { signal },
  );
}

/**
 * Fetch a single agent's rolling-window activity summary via
 * ``GET /v1/agents/:id/summary?period=&bucket=``. Drives the
 * `/agents` table's KPI sparklines (period=7d, bucket=day) and the
 * per-agent swimlane modal's header totals.
 *
 * The endpoint is dependency-free of the fleet roster — passing an
 * unknown agent_id returns 200 with zero totals + empty series
 * rather than 404, matching the handler's documented behaviour
 * (the handler itself is responsible for confirming the agent
 * exists before calling the store layer). Callers therefore do
 * not need a null-guard on this return.
 */
export function fetchAgentSummary(
  agentId: string,
  opts: { period: AgentSummaryPeriod; bucket: AgentSummaryBucket },
): Promise<AgentSummaryResponse> {
  const qs = new URLSearchParams({
    period: opts.period,
    bucket: opts.bucket,
  });
  return fetchJson<AgentSummaryResponse>(
    `/v1/agents/${encodeURIComponent(agentId)}/summary?${qs.toString()}`,
  );
}

/**
 * Fetch session detail. When ``eventsLimit`` is provided the server
 * returns at most the N newest events (still sorted ASC). The drawer
 * uses this to cap the initial load on long-running stable sessions;
 * Fleet-side callers continue to call without the arg and
 * receive the full history.
 */
export function fetchSession(id: string, eventsLimit?: number, signal?: AbortSignal): Promise<SessionDetail> {
  const qs = eventsLimit ? `?events_limit=${eventsLimit}` : "";
  return fetchJson<SessionDetail>(`/v1/sessions/${id}${qs}`, signal ? { signal } : undefined);
}

/**
 * Fetch older events for a session via the keyset-cursor variant of
 * GET /v1/events. ``cursor`` is the oldest event the drawer holds, in
 * the server's order (occurred_at, then id; see lib/event-order.ts).
 * The server returns at most ``limit`` rows strictly before it in that
 * order, newest-first, so events that share the cursor's timestamp are
 * neither skipped nor repeated. The drawer merges the result into the
 * shared eventsCache and re-sorts it in the same order.
 */
export function fetchOlderEvents(
  sessionId: string,
  cursor: Pick<AgentEvent, "occurred_at" | "id">,
  limit: number,
): Promise<BulkEventsResponse> {
  // ``from`` is required by the endpoint but a keyset query is already
  // scoped to rows before the cursor; passing the Unix epoch makes the
  // time-window filter a no-op so the cursor is the only bound that
  // matters.
  const sp = new URLSearchParams();
  sp.set("from", "1970-01-01T00:00:00Z");
  sp.set("session_id", sessionId);
  sp.set("before", cursor.occurred_at);
  sp.set("before_id", cursor.id);
  sp.set("order", "desc");
  sp.set("limit", String(limit));
  return fetchJson<BulkEventsResponse>(`/v1/events?${sp.toString()}`);
}

export async function fetchPolicies(): Promise<Policy[]> {
  try {
    return await fetchJson<Policy[]>("/v1/policies");
  } catch {
    return [];
  }
}

export async function createPolicy(data: PolicyRequest): Promise<Policy> {
  const res = await apiFetch(`/v1/policies`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  if (!res.ok) {
    throw await apiErrorFromBody(res, "POST /v1/policies");
  }
  return res.json() as Promise<Policy>;
}

export async function updatePolicy(id: string, data: PolicyRequest): Promise<Policy> {
  const res = await apiFetch(`/v1/policies/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  if (!res.ok) {
    throw await apiErrorFromBody(res, `PUT /v1/policies/${id}`);
  }
  return res.json() as Promise<Policy>;
}

/** The models a token policy may degrade to: current chat models
 *  priced on each provider's own API. The API rejects a degrade_to
 *  that is not in this list. */
export async function fetchDegradeTargets(signal?: AbortSignal): Promise<PricedModel[]> {
  return fetchJson<PricedModel[]>("/v1/pricing/models", { signal });
}

export async function deletePolicy(id: string): Promise<void> {
  const res = await apiFetch(`/v1/policies/${id}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    throw await apiErrorFromBody(res, `DELETE /v1/policies/${id}`);
  }
}

/** The response header POST /v1/directives sets to how many directive
 *  rows the request created: 1 for one session, one per run reached for
 *  an agent or a flavor (api/internal/handlers/directives.go). */
export const DIRECTIVE_COUNT_HEADER = "X-Directive-Count";

/** POST /v1/directives: the last row created and how many the request
 *  created. A rejection throws an ApiError carrying the API's reason. */
async function postDirective(
  data: DirectiveRequest | CustomDirectiveRequest,
): Promise<DirectiveCreated> {
  // The API reads an empty id as an absent one, and a custom directive
  // that also names a flavor would then go to every live run of it that
  // is not a sub-agent.
  if (
    ("session_id" in data && !data.session_id) ||
    ("agent_id" in data && !data.agent_id)
  ) {
    throw new Error("The directive was not sent: the run or agent it is for has no ID.");
  }
  const res = await apiFetch(`/v1/directives`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  if (!res.ok) {
    throw await apiErrorFromBody(res, "POST /v1/directives");
  }
  const directive = (await res.json()) as Directive;
  return { directive, count: directiveCount(res) };
}

/** The run count a directive response's header carries, or null when
 *  the header is missing or not a count. */
function directiveCount(res: Response): number | null {
  const raw = res.headers.get(DIRECTIVE_COUNT_HEADER);
  if (raw === null || raw.trim() === "") return null;
  const n = Number(raw);
  return Number.isInteger(n) && n >= 0 ? n : null;
}

/** Create a shutdown: one session (``session_id``), every live run of
 *  an agent that can take a stop (``agent_id``), or a flavor
 *  (``shutdown_flavor``). */
export function createDirective(data: DirectiveRequest): Promise<DirectiveCreated> {
  return postDirective(data);
}

export async function fetchEventContent(eventId: string): Promise<EventContent | null> {
  try {
    return await fetchJson<EventContent>(`/v1/events/${eventId}/content`);
  } catch {
    return null; // 404 or error
  }
}

export async function fetchSearch(query: string, signal?: AbortSignal): Promise<SearchResults> {
  return fetchJson<SearchResults>(`/v1/search?q=${encodeURIComponent(query)}`, { signal });
}

/**
 * Return distinct flavor strings seen across recent sessions. The
 * fleet response is agent-keyed and does not group
 * sessions by flavor, so this helper sources the list from the
 * paginated /v1/sessions endpoint. Used by the policy editor and
 * directive trigger forms that still scope on sessions.flavor.
 *
 * Best-effort: returns [] on any network / parse failure so callers
 * (PolicyEditor dropdown, Directives flavor filter) render an empty
 * list rather than erroring out. The dropdowns accept free-form
 * input so an empty fetch is survivable.
 */
export async function fetchFlavors(): Promise<string[]> {
  try {
    // Server caps the sessions page at 100. Fetching more than that
    // requires paginating; for the policy-editor / directive-trigger
    // dropdowns one page of recent sessions is sufficient since the
    // dropdown is a hint, not an authoritative flavor list.
    const resp = await fetchSessions({ limit: 100, offset: 0 });
    const seen = new Set<string>();
    for (const s of resp.sessions) {
      if (s.flavor) seen.add(s.flavor);
    }
    return [...seen].sort();
  } catch {
    return [];
  }
}

export async function fetchCustomDirectives(flavor?: string): Promise<CustomDirective[]> {
  const url = flavor ? `/v1/directives/custom?flavor=${encodeURIComponent(flavor)}` : '/v1/directives/custom';
  const resp = await fetchJson<{ directives: CustomDirective[] }>(url);
  return (resp.directives ?? []).map(withFormParameters);
}

/** Send a custom directive to one session, every live session of a
 *  flavor that is not a sub-agent, or the live runs of an agent that run it (see
 *  CustomDirectiveRequest). */
export function triggerCustomDirective(
  data: CustomDirectiveRequest,
): Promise<DirectiveCreated> {
  return postDirective(data);
}

export interface BulkEventsParams {
  from: string;
  to?: string;
  flavor?: string;
  /** Legacy single-value event-type filter (drawer pagination). */
  event_type?: string;
  session_id?: string;
  /** Scope to every event across all of one agent's runs. The
   *  server resolves it through a `sessions` subquery. */
  agent_id?: string;
  order?: "asc" | "desc";
  limit?: number;
  offset?: number;
  /** Keyset cursor: the ``occurred_at`` and ``id`` of the oldest event
   *  the caller holds. With ``order: "desc"`` the page continues
   *  strictly before that event in the server's order. */
  before?: string;
  before_id?: string;
  /** Event-grain facet filters — multi-value, OR within a
   *  dimension, AND across dimensions. */
  event_types?: string[];
  models?: string[];
  frameworks?: string[];
  error_types?: string[];
  close_reasons?: string[];
  estimated_via?: string[];
  matched_entry_ids?: string[];
  originating_call_contexts?: string[];
  mcp_servers?: string[];
  /** Runtime-context facet filters sourced from
   *  ``sessions.context``. Each maps to the corresponding server
   *  ``EventsParams`` field; the ``hosts`` field serialises as
   *  ``host`` query params resolved server-side against the
   *  ``sessions.context->>'hostname'`` JSONB key. The
   *  ``os_values`` field serialises as the bare ``os`` query
   *  param — the TS name keeps the conventional plural suffix
   *  the other context fields use (``archs``, ``users``, ...)
   *  without colliding with the ``os`` keyword and JS string
   *  prototype shape. */
  os_values?: string[];
  archs?: string[];
  hosts?: string[];
  users?: string[];
  git_branches?: string[];
  git_repos?: string[];
  orchestrations?: string[];
  python_versions?: string[];
  process_names?: string[];
  terminal?: boolean;
  /** Free-text ILIKE search across event_type, model, session_id,
   *  and the session's agent_name / framework. Powers the `/events`
   *  page top-of-page search bar. */
  q?: string;
}

export interface BulkEventsResponse {
  events: AgentEvent[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

/** Builds the `/v1/events` query string shared by `fetchBulkEvents`
 *  and `fetchEventFacets` so the two never drift on filter
 *  serialization. */
function buildEventsQuery(params: BulkEventsParams): URLSearchParams {
  const sp = new URLSearchParams();
  sp.set("from", params.from);
  if (params.to) sp.set("to", params.to);
  if (params.flavor) sp.set("flavor", params.flavor);
  if (params.event_type) sp.append("event_type", params.event_type);
  if (params.session_id) sp.set("session_id", params.session_id);
  if (params.agent_id) sp.set("agent_id", params.agent_id);
  if (params.order) sp.set("order", params.order);
  if (params.limit !== undefined) sp.set("limit", String(params.limit));
  if (params.offset !== undefined) sp.set("offset", String(params.offset));
  if (params.before) sp.set("before", params.before);
  if (params.before_id) sp.set("before_id", params.before_id);
  for (const v of params.event_types ?? []) sp.append("event_type", v);
  for (const v of params.models ?? []) sp.append("model", v);
  for (const v of params.frameworks ?? []) sp.append("framework", v);
  for (const v of params.error_types ?? []) sp.append("error_type", v);
  for (const v of params.close_reasons ?? []) sp.append("close_reason", v);
  for (const v of params.estimated_via ?? []) sp.append("estimated_via", v);
  for (const v of params.matched_entry_ids ?? [])
    sp.append("matched_entry_id", v);
  for (const v of params.originating_call_contexts ?? [])
    sp.append("originating_call_context", v);
  for (const v of params.mcp_servers ?? []) sp.append("mcp_server", v);
  for (const v of params.os_values ?? []) sp.append("os", v);
  for (const v of params.archs ?? []) sp.append("arch", v);
  for (const v of params.hosts ?? []) sp.append("host", v);
  for (const v of params.users ?? []) sp.append("user", v);
  for (const v of params.git_branches ?? []) sp.append("git_branch", v);
  for (const v of params.git_repos ?? []) sp.append("git_repo", v);
  for (const v of params.orchestrations ?? []) sp.append("orchestration", v);
  for (const v of params.python_versions ?? [])
    sp.append("python_version", v);
  for (const v of params.process_names ?? []) sp.append("process_name", v);
  if (params.terminal !== undefined) {
    sp.set("terminal", String(params.terminal));
  }
  if (params.q) sp.set("q", params.q);
  return sp;
}

export function fetchBulkEvents(
  params: BulkEventsParams,
  signal?: AbortSignal,
): Promise<BulkEventsResponse> {
  return fetchJson<BulkEventsResponse>(
    `/v1/events?${buildEventsQuery(params).toString()}`,
    { signal },
  );
}

/** Fetches per-dimension facet chip counts for the `/events`
 *  sidebar — `GET /v1/events?...&facets=true`. Same filter params
 *  as `fetchBulkEvents`; pagination params are ignored server-side. */
export function fetchEventFacets(
  params: BulkEventsParams,
  signal?: AbortSignal,
): Promise<EventFacets> {
  const sp = buildEventsQuery(params);
  sp.set("facets", "true");
  return fetchJson<EventFacets>(`/v1/events?${sp.toString()}`, { signal });
}

export interface SessionsParams {
  q?: string;
  from?: string;
  to?: string;
  state?: string[];
  flavor?: string[];
  /** Single-agent filter. Empty = no filter. */
  agent_id?: string;
  /**
   * Filter by sessions.agent_type. Locked vocabulary
   * (``coding`` / ``production``). Repeatable: OR within the group,
   * AND with every other filter.
   */
  agent_type?: string[];
  /**
   * Filter on sessions.context.frameworks[] -- repeatable. Values
   * are the full name/version strings emitted by the sensor's
   * FrameworkCollector (e.g. "langgraph/1.1.6"). Server side this
   * maps to the ?| JSONB-array-contains-any operator.
   */
  framework?: string[];
  /**
   * Generic scalar-key context filters. Every key listed here maps
   * to a repeatable query param on ``/v1/sessions`` and a
   * ``context->>'<key>' IN (...)`` WHERE fragment on the server.
   * Keys outside this whitelist are silently dropped by the handler
   * -- safe against typos and injection. Keep in sync with
   * api/internal/store/sessions.go::AllowedContextFilterKeys.
   */
  user?: string[];
  os?: string[];
  arch?: string[];
  hostname?: string[];
  process_name?: string[];
  node_version?: string[];
  python_version?: string[];
  git_branch?: string[];
  /** Filter-only (no facet). Powers deep-link triage of a single
   *  commit across the fleet. */
  git_commit?: string[];
  git_repo?: string[];
  orchestration?: string[];
  /**
   * Filter to sessions that emitted an llm_error or failed
   * tool_call event of one of the listed taxonomy values (rate_limit, authentication,
   * etc.). Repeatable; OR within the dimension, AND with every
   * other filter. Backed by an EXISTS subquery over the events
   * table on the API side.
   */
  error_type?: string[];
  /**
   * Filter to sessions that emitted at least one policy enforcement
   * event of the listed types. Vocabulary: ``policy_warn`` |
   * ``policy_degrade`` | ``policy_block``. Repeatable; OR within the
   * dimension. Closed-set validated server-side — out-of-band values
   * 400.
   */
  policy_event_type?: string[];
  /**
   * Filter to sessions that connected to at least one MCP
   * server with a matching name. Repeatable; OR within. Backed by an
   * EXISTS subquery against ``sessions.context.mcp_servers`` JSONB on
   * the API side. Powers the Investigate MCP SERVER facet.
   */
  mcp_server?: string[];
  /**
   * Sub-agent observability filters. ``parent_session_id``
   * scopes to children of one specific parent (powers the
   * SubAgentsTab "Sub-agents" list). ``agent_role`` is repeatable
   * — backs the Investigate ROLE facet's multi-select shape. The
   * ``has_sub_agents`` / ``is_sub_agent`` booleans back the
   * TOPOLOGY facet checkboxes.
   */
  parent_session_id?: string;
  agent_role?: string[];
  has_sub_agents?: boolean;
  is_sub_agent?: boolean;
  /**
   * When true, augment the page with the parent session of every
   * child session in the result -- even when the parent falls
   * outside the time-range filter or the LIMIT window. Default
   * false preserves exact pagination semantics; the Fleet swimlane
   * opts in so a child whose parent fell off the 100-row page
   * still resolves its topology. Returned ``sessions[]`` may
   * exceed ``Total`` when extra parents land in the response.
   */
  include_parents?: boolean;
  /**
   * Operator-actionable enrichment facet filters. Each repeatable
   * array filter narrows to sessions that emitted at least one
   * matching event. ``terminal`` is a bool toggle. Composes with
   * every other filter via AND.
   */
  close_reason?: string[];
  estimated_via?: string[];
  terminal?: boolean;
  matched_entry_id?: string[];
  originating_call_context?: string[];
  /**
   * When explicitly false, excludes
   * pure children (sessions whose ``parent_session_id`` is set
   * AND that themselves have no descendants), leaving
   * parents-with-children + lone sessions in the response. The
   * Investigate page sets this to false as its default scope.
   * Omit (undefined) preserves the legacy "all sessions" behaviour
   * — the param is tri-state on the wire (omit / true / false).
   */
  include_pure_children?: boolean;
  model?: string;
  sort?: string;
  order?: string;
  limit?: number;
  offset?: number;
}

export async function fetchSessions(params: SessionsParams, signal?: AbortSignal): Promise<SessionsResponse> {
  const sp = new URLSearchParams();
  if (params.q) sp.set("q", params.q);
  if (params.from) sp.set("from", params.from);
  if (params.to) sp.set("to", params.to);
  if (params.state) {
    for (const s of params.state) sp.append("state", s);
  }
  if (params.flavor) {
    for (const f of params.flavor) sp.append("flavor", f);
  }
  if (params.agent_id) sp.set("agent_id", params.agent_id);
  if (params.agent_type) {
    for (const a of params.agent_type) sp.append("agent_type", a);
  }
  if (params.framework) {
    for (const fw of params.framework) sp.append("framework", fw);
  }
  // Generic scalar-key context filters. Iterated via the shared key
  // list so adding a new key is a one-line change here plus the
  // whitelist update on the server.
  for (const key of [
    "user",
    "os",
    "arch",
    "hostname",
    "process_name",
    "node_version",
    "python_version",
    "git_branch",
    "git_commit",
    "git_repo",
    "orchestration",
  ] as const) {
    const values = params[key];
    if (values) {
      for (const v of values) sp.append(key, v);
    }
  }
  if (params.error_type) {
    for (const et of params.error_type) sp.append("error_type", et);
  }
  if (params.policy_event_type) {
    for (const pt of params.policy_event_type) sp.append("policy_event_type", pt);
  }
  if (params.mcp_server) {
    for (const m of params.mcp_server) sp.append("mcp_server", m);
  }
  if (params.parent_session_id) sp.set("parent_session_id", params.parent_session_id);
  if (params.agent_role) {
    for (const r of params.agent_role) sp.append("agent_role", r);
  }
  if (params.has_sub_agents) sp.set("has_sub_agents", "true");
  if (params.is_sub_agent) sp.set("is_sub_agent", "true");
  if (params.include_parents) sp.set("include_parents", "true");
  if (params.close_reason) {
    for (const v of params.close_reason) sp.append("close_reason", v);
  }
  if (params.estimated_via) {
    for (const v of params.estimated_via) sp.append("estimated_via", v);
  }
  if (params.terminal) sp.set("terminal", "true");
  if (params.matched_entry_id) {
    for (const v of params.matched_entry_id) sp.append("matched_entry_id", v);
  }
  if (params.originating_call_context) {
    for (const v of params.originating_call_context)
      sp.append("originating_call_context", v);
  }
  if (params.include_pure_children !== undefined) {
    sp.set(
      "include_pure_children",
      params.include_pure_children ? "true" : "false",
    );
  }
  if (params.model) sp.set("model", params.model);
  if (params.sort) sp.set("sort", params.sort);
  if (params.order) sp.set("order", params.order);
  if (params.limit) sp.set("limit", String(params.limit));
  if (params.offset) sp.set("offset", String(params.offset));
  return fetchJson<SessionsResponse>(`/v1/sessions?${sp.toString()}`, { signal });
}

export function fetchAnalytics(
  params: AnalyticsParams,
  signal?: AbortSignal,
): Promise<AnalyticsResponse> {
  const searchParams = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value) searchParams.set(key, value);
  });
  return fetchJson<AnalyticsResponse>(`/v1/analytics?${searchParams.toString()}`, { signal });
}

// ---- Access tokens ---------------------------------------------------
//
// All four endpoints run through apiFetch so the bearer token is
// attached. Errors propagate as thrown Error so the Settings page
// can render targeted inline messages per flow (create / rename /
// delete) rather than one global toast.

export function fetchAccessTokens(): Promise<AccessToken[]> {
  return fetchJson<AccessToken[]>("/v1/access-tokens");
}

export async function createAccessToken(name: string): Promise<CreatedAccessToken> {
  const res = await apiFetch("/v1/access-tokens", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) {
    throw await apiErrorFromBody(res, "POST /v1/access-tokens");
  }
  return res.json() as Promise<CreatedAccessToken>;
}

export async function deleteAccessToken(id: string): Promise<void> {
  const res = await apiFetch(`/v1/access-tokens/${id}`, { method: "DELETE" });
  if (!res.ok) {
    throw await apiErrorFromBody(res, `DELETE /v1/access-tokens/${id}`);
  }
}

export async function renameAccessToken(id: string, name: string): Promise<AccessToken> {
  const res = await apiFetch(`/v1/access-tokens/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) {
    throw await apiErrorFromBody(res, `PATCH /v1/access-tokens/${id}`);
  }
  return res.json() as Promise<AccessToken>;
}

// ----- MCP Protection Policy -----

export function fetchGlobalMCPPolicy(): Promise<MCPPolicy> {
  return fetchJson<MCPPolicy>("/v1/mcp-policies/global");
}

export async function fetchFlavorMCPPolicy(
  flavor: string,
): Promise<MCPPolicy | null> {
  const res = await apiFetch(`/v1/mcp-policies/${encodeURIComponent(flavor)}`);
  if (res.status === 404) return null;
  if (!res.ok) {
    throw await apiErrorFromBody(res, `/v1/mcp-policies/${encodeURIComponent(flavor)}`);
  }
  return res.json() as Promise<MCPPolicy>;
}

export function createFlavorMCPPolicy(
  flavor: string,
  body: MCPPolicyMutation,
): Promise<MCPPolicy> {
  return fetchJson<MCPPolicy>(
    `/v1/mcp-policies/${encodeURIComponent(flavor)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

export function updateGlobalMCPPolicy(
  body: MCPPolicyMutation,
): Promise<MCPPolicy> {
  return fetchJson<MCPPolicy>("/v1/mcp-policies/global", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function updateFlavorMCPPolicy(
  flavor: string,
  body: MCPPolicyMutation,
): Promise<MCPPolicy> {
  return fetchJson<MCPPolicy>(
    `/v1/mcp-policies/${encodeURIComponent(flavor)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

export async function deleteFlavorMCPPolicy(flavor: string): Promise<void> {
  const res = await apiFetch(`/v1/mcp-policies/${encodeURIComponent(flavor)}`, {
    method: "DELETE",
  });
  if (!res.ok && res.status !== 404) {
    throw await apiErrorFromBody(res, `DELETE /v1/mcp-policies/${encodeURIComponent(flavor)}`);
  }
}

export function resolveMCPPolicy(params: {
  flavor?: string;
  server_url: string;
  server_name: string;
}): Promise<MCPPolicyResolveResult> {
  const qs = new URLSearchParams({
    server_url: params.server_url,
    server_name: params.server_name,
  });
  if (params.flavor) qs.set("flavor", params.flavor);
  return fetchJson<MCPPolicyResolveResult>(
    `/v1/mcp-policies/resolve?${qs.toString()}`,
  );
}

export function listMCPPolicyAuditLog(
  flavorOrGlobal: string,
  params: {
    event_type?: string;
    from?: string;
    to?: string;
    limit?: number;
    offset?: number;
  } = {},
): Promise<MCPPolicyAuditLog[]> {
  const qs = new URLSearchParams();
  if (params.event_type) qs.set("event_type", params.event_type);
  if (params.from) qs.set("from", params.from);
  if (params.to) qs.set("to", params.to);
  if (params.limit) qs.set("limit", String(params.limit));
  if (params.offset) qs.set("offset", String(params.offset));
  const path =
    `/v1/mcp-policies/${encodeURIComponent(flavorOrGlobal)}/audit-log`
    + (qs.toString() ? `?${qs.toString()}` : "");
  return fetchJson<MCPPolicyAuditLog[]>(path);
}

export function getMCPPolicyMetrics(
  flavorOrGlobal: string,
  period: "24h" | "7d" | "30d" = "24h",
): Promise<MCPPolicyMetrics> {
  return fetchJson<MCPPolicyMetrics>(
    `/v1/mcp-policies/${encodeURIComponent(flavorOrGlobal)}/metrics?period=${period}`,
  );
}

export function listMCPPolicyTemplates(): Promise<MCPPolicyTemplate[]> {
  return fetchJson<MCPPolicyTemplate[]>("/v1/mcp-policies/templates");
}

export function applyMCPPolicyTemplate(
  flavor: string,
  templateName: string,
): Promise<MCPPolicy> {
  return fetchJson<MCPPolicy>(
    `/v1/mcp-policies/${encodeURIComponent(flavor)}/apply_template`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ template: templateName }),
    },
  );
}
