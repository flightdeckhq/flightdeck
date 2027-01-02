/**
 * A fleet larger than the 200 agents the fleet endpoint returns at most,
 * for the ``Tnn-large-fleet-...`` specs.
 *
 * Each of them writes a fleet of its own before its tests and removes it
 * after them, so that two that run at the same time do not meet, and the
 * other specs meet neither for long. It is written and removed with psql:
 * the ingestion API dates an agent's last signal itself, and these must be
 * old, and no endpoint deletes an agent. They are on a host of
 * ``PRIVATE_FIXTURE_HOSTS``, so the next run's pre-flight removes what an
 * interrupted run left.
 */
import { spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { expect, type APIRequestContext } from "@playwright/test";
import { PRIVATE_FIXTURE_HOSTS } from "./_private-fixtures";
import { API_URL, POSTGRES_CONTAINER, POSTGRES_DB } from "./_stack";

/** How many agents the fleet endpoint returns at most, which is what the
 *  Fleet page loads. */
export const FLEET_ENDPOINT_MAX = 200;

/** Agents without a family. Each was seen an hour before the one of the
 *  next lower number, the first ten days ago: longer ago than any seeded
 *  agent, so the fleet endpoint still returns those, and none of the last
 *  ones here. */
const LONE_AGENTS = 250;

export interface LargeFleet {
  /** What its agents' names start with, and the name of their user, by
   *  which the Agents page can be filtered to them. */
  name: string;
  /** How many agents it has: the lone ones, the parent and the sub-agent. */
  size: number;
  /** The lone agent seen longest ago. */
  oldest: string;
  /** An agent seen a minute ago, and its sub-agent, seen longer ago than
   *  any other agent. */
  parent: string;
  subAgent: string;
}

/** Run ``sql`` in one transaction of the stack's Postgres, with ``fleet``
 *  as the psql variable of that name. */
function psql(sql: string, fleet: string): void {
  const result = spawnSync(
    "docker",
    ["exec", "-i", POSTGRES_CONTAINER, "psql", "-U", "flightdeck", "-d", POSTGRES_DB,
      "-q", "-v", "ON_ERROR_STOP=1", "-v", `fleet=${fleet}`],
    { input: `BEGIN;\n${sql}\nCOMMIT;\n`, encoding: "utf8" },
  );
  if (result.status !== 0) {
    throw new Error(`large fleet: psql exited ${result.status}: ${result.error?.message ?? result.stderr}`);
  }
}

// An agent's id and its run's are derived from its name.
const WRITE_SQL = `
CREATE TEMP TABLE big ON COMMIT DROP AS
  SELECT :'fleet' || '-agent-' || lpad(n::text, 3, '0') AS name,
         now() - interval '10 days' - n * interval '1 hour' AS seen,
         NULL::text AS parent
    FROM generate_series(1, ${LONE_AGENTS}) n
  UNION ALL SELECT :'fleet' || '-parent', now() - interval '1 minute', NULL
  UNION ALL SELECT :'fleet' || '-archivist', now() - interval '400 days', :'fleet' || '-parent';
INSERT INTO agents (agent_id, agent_type, client_type, agent_name, user_name, hostname,
                    first_seen_at, last_seen_at, total_sessions, total_tokens)
  SELECT md5('agent:' || name)::uuid, 'production', 'flightdeck_sensor', name, :'fleet',
         '${PRIVATE_FIXTURE_HOSTS.largeFleet}', seen, seen, 1, 0
    FROM big;
INSERT INTO sessions (session_id, agent_id, agent_name, flavor, agent_type, client_type, host,
                      state, started_at, last_seen_at, ended_at, tokens_used, parent_session_id, context)
  SELECT md5('run:' || name)::uuid, md5('agent:' || name)::uuid, name, 'e2e-large-fleet', 'production',
         'flightdeck_sensor', '${PRIVATE_FIXTURE_HOSTS.largeFleet}', 'closed', seen, seen, seen, 0,
         md5('run:' || parent)::uuid, '{"os": "Linux"}'::jsonb
    FROM big;
`;

const REMOVE_SQL = `
DELETE FROM sessions WHERE agent_id IN (SELECT agent_id FROM agents WHERE user_name = :'fleet');
DELETE FROM agents WHERE user_name = :'fleet';
`;

/** Write a large fleet under a name of its own. Remove it with
 *  ``removeLargeFleet``. */
export function writeLargeFleet(): LargeFleet {
  const name = `e2e-large-fleet-${randomUUID().slice(0, 8)}`;
  psql(WRITE_SQL, name);
  return {
    name,
    size: LONE_AGENTS + 2,
    oldest: `${name}-agent-${LONE_AGENTS}`,
    parent: `${name}-parent`,
    subAgent: `${name}-archivist`,
  };
}

export function removeLargeFleet(fleet: LargeFleet | undefined): void {
  if (fleet) psql(REMOVE_SQL, fleet.name);
}

/** Check that ``name`` is an agent the fleet endpoint does not return:
 *  without that a spec would pass on a page that lists only those. */
export async function expectBeyondTheFleetEndpoint(request: APIRequestContext, name: string): Promise<void> {
  const resp = await request.get(`${API_URL}/v1/fleet?page=1&per_page=${FLEET_ENDPOINT_MAX}`);
  expect(resp.ok(), `the fleet answers (HTTP ${resp.status()})`).toBe(true);
  const { agents, total } = (await resp.json()) as { agents: { agent_name: string }[]; total: number };
  expect(total).toBeGreaterThan(FLEET_ENDPOINT_MAX);
  expect(agents).toHaveLength(FLEET_ENDPOINT_MAX);
  expect(agents.map((a) => a.agent_name)).not.toContain(name);
}
