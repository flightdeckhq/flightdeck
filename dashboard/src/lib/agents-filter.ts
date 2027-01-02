import type { SessionState } from "@/lib/types";
import type { AgentType, ClientType } from "@/lib/agent-identity";

/**
 * Active filter chip selection on the `/agents` table. Each
 * dimension is a Set of allowed values; an empty Set means "no
 * filter on this dimension". Filters compose AND across
 * dimensions and OR within (the standard chips pattern matching
 * the Investigate page).
 */
export interface AgentFilterState {
  states: Set<SessionState>;
  agentTypes: Set<AgentType>;
  clientTypes: Set<ClientType>;
  /** Bare-name frameworks observed on the agent's recent
   *  sessions (`recent_sessions[].framework`). */
  frameworks: Set<string>;
  /** Runtime-context dimensions. ``hostnames`` and ``users``
   *  filter the agent-table columns of the same name (single-
   *  valued per agent). The other seven filter the
   *  ``AgentSummary`` projection of the agent's MOST RECENT
   *  session's ``context`` JSONB; an agent with no value (null
   *  field) never matches any non-empty filter on that dim. */
  hostnames: Set<string>;
  users: Set<string>;
  oss: Set<string>;
  archs: Set<string>;
  gitBranches: Set<string>;
  gitRepos: Set<string>;
  orchestrations: Set<string>;
  pythonVersions: Set<string>;
  processNames: Set<string>;
}

export const EMPTY_FILTER: AgentFilterState = {
  states: new Set(),
  agentTypes: new Set(),
  clientTypes: new Set(),
  frameworks: new Set(),
  hostnames: new Set(),
  users: new Set(),
  oss: new Set(),
  archs: new Set(),
  gitBranches: new Set(),
  gitRepos: new Set(),
  orchestrations: new Set(),
  pythonVersions: new Set(),
  processNames: new Set(),
};

/** The filter of each query parameter of GET /v1/agents/families, which
 *  is also the name of its facet in the answer. */
export const AGENT_FILTER_PARAMS = {
  state: "states",
  agent_type: "agentTypes",
  client_type: "clientTypes",
  framework: "frameworks",
  hostname: "hostnames",
  user: "users",
  os: "oss",
  arch: "archs",
  git_branch: "gitBranches",
  git_repo: "gitRepos",
  orchestration: "orchestrations",
  python_version: "pythonVersions",
  process_name: "processNames",
} as const satisfies Record<string, keyof AgentFilterState>;

/** The chip selection as query parameters, without the dimensions that
 *  filter nothing. */
export function filterParams(filter: AgentFilterState): Record<string, string[]> {
  return Object.fromEntries(
    Object.entries(AGENT_FILTER_PARAMS)
      .map(([param, dim]): [string, string[]] => [param, [...filter[dim]]])
      .filter(([, values]) => values.length > 0),
  );
}

/**
 * Toggle a value in a filter dimension. Returns a new Set so
 * React's referential-equality state update fires.
 */
export function toggleFilterValue<T>(dim: Set<T>, value: T): Set<T> {
  const next = new Set(dim);
  if (next.has(value)) next.delete(value);
  else next.add(value);
  return next;
}
