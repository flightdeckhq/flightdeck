import type { ReactNode } from "react";
import type { AgentFacet, SessionState } from "@/lib/types";
import { type AgentType, CLIENT_TYPE_VALUES } from "@/lib/agent-identity";
import { type AgentFilterState, toggleFilterValue } from "@/lib/agents-filter";
import { FacetIcon } from "@/components/facets/FacetIcon";
import { AgentTypeBadge } from "@/components/facets/AgentTypeBadge";
import { ClientTypePill } from "@/components/facets/ClientTypePill";
import { FrameworkPill } from "@/components/facets/FrameworkPill";

/**
 * Fixed width of the `/agents` facet sidebar. No resize handle —
 * the static width matches the `/events` sidebar's resting width
 * for visual rhythm across the two pages. With 13 facet groups the
 * sidebar overflows below the viewport on shorter screens; the
 * container scrolls vertically, which is the same behaviour
 * `/events` has under similar conditions.
 */
export const AGENT_FACET_SIDEBAR_WIDTH = 248;

const STATE_OPTIONS: SessionState[] = [
  "active",
  "idle",
  "stale",
  "lost",
  "closed",
];
const AGENT_TYPE_OPTIONS: AgentType[] = ["coding", "production"];

interface AgentFacetSidebarProps {
  /** Each facet of the listing, by its name as a query parameter; empty
   *  until the first answer. */
  facets: Record<string, AgentFacet>;
  filter: AgentFilterState;
  onChange: (next: AgentFilterState) => void;
}

/**
 * Left-side facet sidebar for the `/agents` table — the same
 * visual pattern as the `/events` (`Investigate.tsx`) sidebar.
 * Renders thirteen facet groups: STATE, AGENT TYPE, CLIENT,
 * FRAMEWORK, plus nine runtime-context dimensions (HOST, USER,
 * OS, ARCH, GIT BRANCH, GIT REPO, ORCHESTRATION, PYTHON,
 * PROCESS). Each group composes AND across groups and OR within.
 * Clicking an entry toggles its value in the active filter set;
 * the parent owns the `AgentFilterState` and asks the API again
 * on each change.
 *
 * Each entry shows its dimension icon, the value label, and an
 * absolute count — the number of agents carrying that value across
 * the whole fleet, whatever the filters.
 *
 * All dynamic groups (FRAMEWORK + the nine runtime-context dims)
 * hide entirely when no agent carries a value in that dimension —
 * no empty placeholder. The API sends each group's most common values
 * and how many more there are; a group says so below its entries.
 */
export function AgentFacetSidebar({
  facets,
  filter,
  onChange,
}: AgentFacetSidebarProps) {
  const countOf = (facet: string, value: string) =>
    facets[facet]?.values.find((v) => v.value === value)?.count ?? 0;
  // The client facet offers the registry's values that some agent
  // carries, in registry order, plus any value the filter already
  // holds so it can still be cleared. A reserved client type with no
  // agents yet does not appear.
  const clientTypeOptions = CLIENT_TYPE_VALUES.filter(
    (c) => countOf("client_type", c) > 0 || filter.clientTypes.has(c),
  );
  const frameworks = facets.framework;

  return (
    <div
      data-testid="agents-facet-sidebar"
      className="relative shrink-0 overflow-y-auto"
      style={{
        width: AGENT_FACET_SIDEBAR_WIDTH,
        borderRight: "1px solid var(--border-subtle)",
        background: "var(--surface)",
      }}
    >
      <FacetGroup label="STATE" testId="agent-filter-state-group" first>
        {STATE_OPTIONS.map((s) => (
          <FacetEntry
            key={s}
            testId={`agent-filter-state-${s}`}
            active={filter.states.has(s)}
            count={countOf("state", s)}
            label={
              <FacetIcon
                groupKey="state"
                value={s}
                testId={`agent-facet-icon-state-${s}`}
              />
            }
            text={s}
            onClick={() =>
              onChange({
                ...filter,
                states: toggleFilterValue(filter.states, s),
              })
            }
          />
        ))}
      </FacetGroup>

      <FacetGroup label="AGENT TYPE" testId="agent-filter-agent-type-group">
        {AGENT_TYPE_OPTIONS.map((t) => (
          <FacetEntry
            key={t}
            testId={`agent-filter-agent-type-${t}`}
            active={filter.agentTypes.has(t)}
            count={countOf("agent_type", t)}
            label={
              <AgentTypeBadge
                agentType={t}
                testId={`agent-facet-icon-agent_type-${t}`}
              />
            }
            onClick={() =>
              onChange({
                ...filter,
                agentTypes: toggleFilterValue(filter.agentTypes, t),
              })
            }
          />
        ))}
      </FacetGroup>

      <FacetGroup label="CLIENT" testId="agent-filter-client-type-group">
        {clientTypeOptions.map((c) => (
          <FacetEntry
            key={c}
            testId={`agent-filter-client-type-${c}`}
            active={filter.clientTypes.has(c)}
            count={countOf("client_type", c)}
            label={
              <ClientTypePill
                clientType={c}
                size="compact"
                testId={`agent-facet-icon-client_type-${c}`}
              />
            }
            onClick={() =>
              onChange({
                ...filter,
                clientTypes: toggleFilterValue(filter.clientTypes, c),
              })
            }
          />
        ))}
      </FacetGroup>

      {frameworks && frameworks.values.length > 0 && (
        <FacetGroup label="FRAMEWORK" testId="agent-filter-framework-group">
          {frameworks.values.map(({ value: fw, count }) => (
            <FacetEntry
              key={fw}
              testId={`agent-filter-framework-${fw}`}
              active={filter.frameworks.has(fw)}
              count={count}
              label={
                <FrameworkPill
                  framework={fw}
                  testId={`agent-facet-icon-framework-${fw}`}
                />
              }
              onClick={() =>
                onChange({
                  ...filter,
                  frameworks: toggleFilterValue(filter.frameworks, fw),
                })
              }
            />
          ))}
          <MoreValues facet={frameworks} testIdSuffix="framework" />
        </FacetGroup>
      )}

      <ContextFacetGroup
        label="HOST"
        groupKey="hostname"
        facet={facets.hostname}
        active={filter.hostnames}
        onToggle={(v) =>
          onChange({
            ...filter,
            hostnames: toggleFilterValue(filter.hostnames, v),
          })
        }
      />
      <ContextFacetGroup
        label="USER"
        groupKey="user"
        facet={facets.user}
        active={filter.users}
        onToggle={(v) =>
          onChange({
            ...filter,
            users: toggleFilterValue(filter.users, v),
          })
        }
      />
      <ContextFacetGroup
        label="OS"
        groupKey="os"
        facet={facets.os}
        active={filter.oss}
        onToggle={(v) =>
          onChange({
            ...filter,
            oss: toggleFilterValue(filter.oss, v),
          })
        }
      />
      <ContextFacetGroup
        label="ARCH"
        groupKey="arch"
        facet={facets.arch}
        active={filter.archs}
        onToggle={(v) =>
          onChange({
            ...filter,
            archs: toggleFilterValue(filter.archs, v),
          })
        }
      />
      <ContextFacetGroup
        label="GIT BRANCH"
        groupKey="git_branch"
        facet={facets.git_branch}
        active={filter.gitBranches}
        onToggle={(v) =>
          onChange({
            ...filter,
            gitBranches: toggleFilterValue(filter.gitBranches, v),
          })
        }
      />
      <ContextFacetGroup
        label="GIT REPO"
        groupKey="git_repo"
        facet={facets.git_repo}
        active={filter.gitRepos}
        onToggle={(v) =>
          onChange({
            ...filter,
            gitRepos: toggleFilterValue(filter.gitRepos, v),
          })
        }
      />
      <ContextFacetGroup
        label="ORCHESTRATION"
        groupKey="orchestration"
        facet={facets.orchestration}
        active={filter.orchestrations}
        onToggle={(v) =>
          onChange({
            ...filter,
            orchestrations: toggleFilterValue(filter.orchestrations, v),
          })
        }
      />
      <ContextFacetGroup
        label="PYTHON"
        groupKey="python_version"
        facet={facets.python_version}
        active={filter.pythonVersions}
        onToggle={(v) =>
          onChange({
            ...filter,
            pythonVersions: toggleFilterValue(filter.pythonVersions, v),
          })
        }
      />
      <ContextFacetGroup
        label="PROCESS"
        groupKey="process_name"
        facet={facets.process_name}
        active={filter.processNames}
        onToggle={(v) =>
          onChange({
            ...filter,
            processNames: toggleFilterValue(filter.processNames, v),
          })
        }
      />
    </div>
  );
}

/**
 * Render a runtime-context facet group — collapses entirely
 * when no agent carries a value in the dimension (parity with the
 * FRAMEWORK group's empty behaviour). The icon resolves via the
 * shared `FacetIcon` so the row vocabulary matches /events.
 */
function ContextFacetGroup({
  label,
  groupKey,
  facet,
  active,
  onToggle,
}: {
  label: string;
  groupKey: string;
  facet: AgentFacet | undefined;
  active: Set<string>;
  onToggle: (value: string) => void;
}) {
  if (!facet || facet.values.length === 0) return null;
  return (
    <FacetGroup label={label} testId={`agent-filter-${groupKey}-group`}>
      {facet.values.map(({ value: v, count }) => (
        <FacetEntry
          key={v}
          testId={`agent-filter-${groupKey}-${v}`}
          active={active.has(v)}
          count={count}
          label={
            <FacetIcon
              groupKey={groupKey}
              value={v}
              testId={`agent-facet-icon-${groupKey}-${v}`}
            />
          }
          text={v}
          onClick={() => onToggle(v)}
        />
      ))}
      <MoreValues facet={facet} testIdSuffix={groupKey} />
    </FacetGroup>
  );
}

/** Says that a group does not list all of its values, and how to reach
 *  the others: the search reads every one of these dimensions. */
function MoreValues({ facet, testIdSuffix }: { facet: AgentFacet; testIdSuffix: string }) {
  if (facet.more === 0) return null;
  return (
    <div
      data-testid={`agent-filter-${testIdSuffix}-more`}
      className="text-(--muted-text)"
      style={{ fontSize: 12, padding: "4px 12px" }}
    >
      {facet.more} more, use the search
    </div>
  );
}

function FacetGroup({
  label,
  testId,
  first,
  children,
}: {
  label: string;
  testId: string;
  first?: boolean;
  children: ReactNode;
}) {
  return (
    <div data-testid={testId}>
      <div
        className="font-semibold uppercase"
        style={{
          fontSize: 10,
          fontWeight: 600,
          letterSpacing: "0.08em",
          color: "var(--muted-text)",
          padding: first ? "12px 12px 6px 12px" : "16px 12px 6px 12px",
        }}
      >
        {label}
      </div>
      {children}
    </div>
  );
}

function FacetEntry({
  testId,
  active,
  count,
  label,
  text,
  onClick,
}: {
  testId: string;
  active: boolean;
  count: number;
  /** The dimension's icon or pill — the visual identity of the
   *  value. */
  label: ReactNode;
  /** Optional text that follows the icon. Omitted when the pill /
   *  badge itself IS the label (AGENT TYPE, CLIENT, FRAMEWORK). */
  text?: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      data-testid={testId}
      data-active={active ? "true" : "false"}
      // Hover tint is a declarative Tailwind variant keyed on
      // data-active — no DOM-style mutation in event handlers. The
      // active fill is the inline `background` below (it always wins
      // over the hover class, so an active entry never tints on
      // hover).
      className="flex w-full items-center cursor-pointer transition-colors duration-150 hover:data-[active=false]:bg-(--bg-elevated)"
      style={{
        fontSize: 13,
        padding: "4px 12px",
        borderRadius: 4,
        color: active ? "var(--primary)" : "var(--text)",
        background: active
          ? "color-mix(in srgb, var(--primary) 15%, transparent)"
          : undefined,
      }}
    >
      <span
        className="flex items-center min-w-0 flex-1"
        style={{ gap: 8 }}
      >
        {label}
        {text && <span className="truncate">{text}</span>}
      </span>
      {/* The secondary shade is too faint on the active entry's tint. */}
      <span style={{ color: active ? "var(--text)" : "var(--muted-text)", fontSize: 12 }}>{count}</span>
    </button>
  );
}
