import { useState, useEffect, useId, useMemo } from "react";
import { useKeyedFetch } from "@/hooks/useKeyedFetch";
import type { CustomDirective, CustomDirectiveParameter } from "@/lib/types";
import { fetchCustomDirectives, fetchFlavors, triggerCustomDirective } from "@/lib/api";
import { useFleetStore } from "@/store/fleet";
import { useNow } from "@/hooks/useNow";
import { directivePageTarget } from "@/lib/directives";
import { truncateSessionId } from "@/lib/events";
import { jsonText, numberOf } from "@/lib/json-text";
import { formatRelativeTime } from "@/lib/time";
import { Card, CardHeader, CardTitle, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectTrigger,
  SelectValue,
  SelectContent,
  SelectItem,
} from "@/components/ui/select";
import { ChevronDown, ChevronRight } from "lucide-react";

// Sentinel <Select> value meaning "no flavor filter". Radix Select cannot
// use an empty string as an item value, so null maps to this token.
const ALL_AGENTS_SENTINEL = "__all__";

/** Stable empty list for the first load. */
const NO_DIRECTIVES: CustomDirective[] = [];

/** A directive whose handler registered within this window is shown
 *  as "registered"; older ones as "may not respond". */
const RECENT_REGISTRATION_MS = 10 * 60 * 1000;

/** How often a directive card re-evaluates that window: a 30 s step
 *  is a twentieth of it, fine-grained enough for a status label. */
const REGISTRATION_CLOCK_TICK_MS = 30_000;

const CODE_SNIPPET = `@flightdeck_sensor.directive(
    name="my_action",
    description="What this does",
)
def my_action(context):
    return {"status": "done"}

flightdeck_sensor.init(
    server="...", token="...")`;

export function Directives() {
  const [flavors, setFlavors] = useState<string[]>([]);
  const [flavorFilter, setFlavorFilter] = useState<string | null>(null);
  const [search, setSearch] = useState("");

  // Re-runs when the flavor filter changes; ``load`` (the Retry
  // button) re-runs the current filter. The previous list stays while
  // the next loads.
  const directivesFetch = useKeyedFetch(flavorFilter ?? "", () =>
    fetchCustomDirectives(flavorFilter ?? undefined),
  );
  const directives: CustomDirective[] = directivesFetch.data ?? NO_DIRECTIVES;
  const loading = directivesFetch.loading;
  const error = directivesFetch.error === null ? null : (directivesFetch.error as Error).message;
  const load = directivesFetch.refetch;

  useEffect(() => {
    void fetchFlavors()
      .then(setFlavors)
      .catch(() => {});
  }, []);

  const filtered = search
    ? directives.filter((d) => d.name.toLowerCase().includes(search.toLowerCase()))
    : directives;

  return (
    <div className="h-full overflow-auto p-6">
      <div className="mb-1">
        <h1 className="text-xl font-semibold text-text">Custom Directives</h1>
        <p className="text-xs text-(--muted-text)">
          Functions registered by agents and callable from the dashboard
        </p>
      </div>

      <div className="mb-4 mt-4 flex items-center gap-3">
        <Select
          value={flavorFilter ?? ALL_AGENTS_SENTINEL}
          onValueChange={(v) => setFlavorFilter(v === ALL_AGENTS_SENTINEL ? null : v)}
        >
          <SelectTrigger
            className="w-48"
            style={{
              height: 32,
              border: "1px solid var(--border)",
              borderRadius: 6,
              background: "var(--surface)",
              padding: "6px 10px",
              fontSize: 13,
              color: "var(--text)",
            }}
          >
            <SelectValue placeholder="All Agents" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL_AGENTS_SENTINEL}>All Agents</SelectItem>
            {flavors.map((f) => (
              <SelectItem key={f} value={f}>
                {f}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <input
          type="text"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search directives..."
          aria-label="Search directives"
          style={{
            height: 32,
            border: "1px solid var(--border)",
            borderRadius: 6,
            background: "var(--surface)",
            padding: "6px 10px",
            fontSize: 13,
            color: "var(--text)",
          }}
          className="placeholder:text-(--muted-text) focus:outline-hidden focus:border-(--primary)"
        />
      </div>

      {error && (
        <div className="mb-4 rounded-md border border-[color-mix(in_srgb,var(--danger)_30%,transparent)] bg-[color-mix(in_srgb,var(--danger)_10%,transparent)] px-3 py-2 text-xs text-(--danger)">
          {error}
          <Button size="sm" className="ml-2 h-5 px-2 text-[11px]" onClick={load}>
            Retry
          </Button>
        </div>
      )}

      {loading && (
        <div className="py-12 text-center text-sm text-(--muted-text)">Loading directives...</div>
      )}

      {!loading && !error && filtered.length === 0 && directives.length === 0 && (
        <div className="py-12 text-center">
          <p className="mb-4 text-sm text-(--muted-text)">
            No custom directives registered yet. Add @flightdeck_sensor.directive() to your agent
            code and call init() to register directives here.
          </p>
          <pre className="mx-auto inline-block rounded-sm border border-border bg-surface-hover p-4 text-left text-xs text-text">
            {CODE_SNIPPET}
          </pre>
        </div>
      )}

      {!loading && !error && filtered.length === 0 && directives.length > 0 && (
        <div className="py-12 text-center text-sm text-(--muted-text)">
          No directives match &quot;{search}&quot;
        </div>
      )}

      {!loading && !error && filtered.length > 0 && (
        <div className="space-y-3">
          {filtered.map((d) => (
            <DirectiveCard key={d.id} directive={d} />
          ))}
        </div>
      )}
    </div>
  );
}

/** "1 research-agent run" / "3 research-agent runs": the runs a send to
 *  the flavor reached, or "the live research-agent runs" when the API
 *  did not say how many. */
function flavorRunsLabel(count: number | null, flavor: string): string {
  if (count === null) return `the live ${flavor} runs`;
  return `${count} ${flavor} ${count === 1 ? "run" : "runs"}`;
}

function DirectiveCard({ directive }: { directive: CustomDirective }) {
  const { flavors } = useFleetStore();
  const [paramsOpen, setParamsOpen] = useState(false);
  const [triggerOpen, setTriggerOpen] = useState(false);
  const [targetMode, setTargetMode] = useState<"session" | "flavor">("flavor");
  const [sessionId, setSessionId] = useState("");

  // Sessions of this directive's flavor for targeting indicators
  const flavorSessions = useMemo(() => {
    const result: { session_id: string; state: string }[] = [];
    for (const f of flavors) {
      if (f.flavor === directive.flavor) {
        for (const s of f.sessions) {
          if (s.state === "active" || s.state === "idle") {
            result.push({ session_id: s.session_id, state: s.state });
          }
        }
      }
    }
    return result;
  }, [flavors, directive.flavor]);

  const now = useNow(REGISTRATION_CLOCK_TICK_MS);
  const isRecentlyRegistered = directive.last_seen_at &&
    now - new Date(directive.last_seen_at).getTime() < RECENT_REGISTRATION_MS;
  const [params, setParams] = useState<Record<string, unknown>>(() => {
    const defaults: Record<string, unknown> = {};
    for (const p of directive.parameters) {
      if (p.default !== undefined && p.default !== null) {
        defaults[p.name] = p.default;
      } else if (p.type === "boolean") {
        defaults[p.name] = false;
      } else {
        defaults[p.name] = "";
      }
    }
    return defaults;
  });
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; message: string } | null>(null);

  function updateParam(name: string, value: unknown) {
    setParams((prev) => ({ ...prev, [name]: value }));
  }

  const target = directivePageTarget(targetMode, sessionId, directive.flavor);
  const targetProblemId = useId();

  async function handleSubmit() {
    const fields = target.fields;
    if (fields === null) return;
    setSubmitting(true);
    setResult(null);
    try {
      const { count } = await triggerCustomDirective({
        action: "custom",
        directive_name: directive.name,
        fingerprint: directive.fingerprint,
        ...fields,
        parameters: directive.parameters.length > 0 ? params : undefined,
      });
      const label =
        fields.session_id !== undefined
          ? `run ${fields.session_id}`
          : `${flavorRunsLabel(count, directive.flavor)}, sub-agent runs not included`;
      setResult({ ok: true, message: `Directive sent to ${label}. Results will appear in the run timeline.` });
    } catch (e) {
      setResult({ ok: false, message: (e as Error).message });
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-3">
        <div>
          <CardTitle className="text-sm font-bold">{directive.name}</CardTitle>
          {directive.description && (
            <p className="mt-0.5 text-xs text-(--muted-text)">{directive.description}</p>
          )}
        </div>
        <Badge>{directive.flavor}</Badge>
      </CardHeader>
      <CardContent>
        <div className="flex items-center gap-4 text-[11px] text-(--muted-text)">
          <span>Last seen: {formatRelativeTime(directive.last_seen_at)}</span>
          <span>
            Registered: {new Date(directive.registered_at).toLocaleDateString()}
          </span>
        </div>

        {directive.parameters.length > 0 && (
          <button
            className="mt-2 flex items-center gap-1 text-[11px] text-(--muted-text) hover:text-text"
            onClick={() => setParamsOpen(!paramsOpen)}
          >
            {paramsOpen ? (
              <ChevronDown className="h-3 w-3" />
            ) : (
              <ChevronRight className="h-3 w-3" />
            )}
            Parameters ({directive.parameters.length})
          </button>
        )}

        {paramsOpen && (
          <div className="mt-1.5 space-y-1 rounded-sm border border-border p-2">
            {directive.parameters.map((p) => (
              <div key={p.name} className="text-[11px]">
                <span className="font-mono font-semibold text-text">{p.name}</span>
                <span className="ml-1 text-(--muted-text)">({p.type})</span>
                {p.required && (
                  <span className="ml-1 text-(--danger)">required</span>
                )}
                {p.description && (
                  <span className="ml-1 text-(--muted-text)">— {p.description}</span>
                )}
                {p.options && p.options.length > 0 && (
                  <span className="ml-1 text-(--muted-text)">
                    options: {p.options.join(", ")}
                  </span>
                )}
                {p.default !== null && p.default !== undefined && (
                  <span className="ml-1 text-(--muted-text)">
                    default: {jsonText(p.default)}
                  </span>
                )}
              </div>
            ))}
          </div>
        )}

        <div className="mt-3">
          {!triggerOpen ? (
            <Button
              size="sm"
              className="h-6 px-3 text-[11px]"
              onClick={() => setTriggerOpen(true)}
            >
              Trigger
            </Button>
          ) : (
            <div className="space-y-2 rounded-sm border border-border p-2">
              <div className="flex items-center gap-2">
                <label className="text-[11px] text-(--muted-text)">Target:</label>
                <Select
                  value={targetMode}
                  onValueChange={(v) => setTargetMode(v as "session" | "flavor")}
                >
                  <SelectTrigger
                    className="h-6 min-w-40 max-w-full gap-1 text-[11px]"
                    aria-label="Target"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="flavor">
                      All {directive.flavor} runs except sub-agents
                    </SelectItem>
                    <SelectItem value="session">Specific run</SelectItem>
                  </SelectContent>
                </Select>
                {targetMode === "session" && (
                  <input
                    type="text"
                    value={sessionId}
                    onChange={(e) => setSessionId(e.target.value)}
                    placeholder="Run ID"
                    aria-label="Run ID"
                    aria-invalid={target.problem !== null && sessionId.trim() !== ""}
                    aria-describedby={target.problem !== null ? targetProblemId : undefined}
                    className="h-6 rounded-sm border border-border bg-surface px-1.5 text-[11px] text-text focus:outline-hidden focus:ring-1 focus:ring-(--primary)"
                  />
                )}
              </div>

              {/* Targeting indicators */}
              {targetMode === "flavor" && (
                <div className="text-[11px]" style={{ color: "var(--muted-text)" }} data-testid="flavor-disclaimer">
                  Sub-agent runs are not included. A custom directive reaches the run it is sent
                  to; sub-agents run in their parent&apos;s process, so send it to the parent run.
                  Runs on older sensor versions may skip this directive.
                </div>
              )}
              {targetMode === "session" && flavorSessions.length > 0 && (
                <div className="space-y-0.5">
                  {flavorSessions.map((s) => (
                    <div key={s.session_id} className="flex items-center gap-1.5 text-[11px]">
                      <span
                        className="inline-block rounded-full"
                        style={{
                          width: 6,
                          height: 6,
                          background: isRecentlyRegistered
                            ? "var(--status-active)"
                            : "var(--status-idle)",
                          flexShrink: 0,
                        }}
                        data-testid="session-status-dot"
                      />
                      <span className="font-mono" style={{ color: "var(--text-secondary)" }}>
                        {truncateSessionId(s.session_id)}
                      </span>
                      <span style={{ color: isRecentlyRegistered ? "var(--status-active)" : "var(--status-idle)" }}>
                        {isRecentlyRegistered ? "registered" : "may not respond"}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {directive.parameters.length > 0 && (
                <div className="space-y-1.5">
                  {directive.parameters.map((p) => (
                    <ParamInput
                      key={p.name}
                      param={p}
                      value={params[p.name]}
                      onChange={(v) => updateParam(p.name, v)}
                    />
                  ))}
                </div>
              )}

              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  className="h-6 px-3 text-[11px]"
                  onClick={handleSubmit}
                  disabled={submitting || target.problem !== null}
                  aria-describedby={target.problem !== null ? targetProblemId : undefined}
                >
                  {submitting ? "Sending..." : "Send Directive"}
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-6 px-2 text-[11px]"
                  onClick={() => {
                    setTriggerOpen(false);
                    setResult(null);
                  }}
                >
                  Cancel
                </Button>
                {target.problem !== null && (
                  <span
                    id={targetProblemId}
                    data-testid="directive-target-problem"
                    className="text-[11px]"
                    style={{ color: "var(--text-secondary)" }}
                  >
                    {target.problem}
                  </span>
                )}
              </div>

              {result && (
                <div
                  role={result.ok ? "status" : "alert"}
                  className={`text-[11px] ${result.ok ? "text-success" : "text-(--danger)"}`}
                >
                  {result.message}
                </div>
              )}
            </div>
          )}
        </div>
      </CardContent>
    </Card>
  );
}

function ParamInput({
  param,
  value,
  onChange,
}: {
  param: CustomDirectiveParameter;
  value: unknown;
  onChange: (value: unknown) => void;
}) {
  const label = (
    <label className="text-[11px] text-(--muted-text) block mb-0.5">
      {param.name}
      {param.required && <span className="text-(--danger)"> *</span>}
    </label>
  );

  if (param.type === "boolean") {
    return (
      <div className="flex items-center gap-1.5">
        <input
          type="checkbox"
          checked={Boolean(value)}
          onChange={(e) => onChange(e.target.checked)}
          className="accent-(--primary)"
          aria-label={param.name}
        />
        <span className="text-[11px] text-(--muted-text)">{param.name}</span>
      </div>
    );
  }

  if (param.type === "string" && param.options && param.options.length > 0) {
    return (
      <div>
        {label}
        <Select value={jsonText(value ?? "")} onValueChange={(v) => onChange(v)}>
          <SelectTrigger className="h-6 text-[11px]">
            <SelectValue placeholder={`Select ${param.name}`} />
          </SelectTrigger>
          <SelectContent>
            {param.options.map((opt) => (
              <SelectItem key={opt} value={opt}>
                {opt}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    );
  }

  if (param.type === "integer" || param.type === "float") {
    return (
      <div>
        {label}
        <input
          type="number"
          step={param.type === "integer" ? 1 : 0.01}
          value={value === "" ? "" : numberOf(value)}
          onChange={(e) => onChange(e.target.value === "" ? "" : Number(e.target.value))}
          placeholder={param.description || param.name}
          aria-label={param.name}
          className="w-full rounded-sm border border-border bg-surface px-1.5 py-0.5 text-[11px] text-text focus:outline-hidden focus:ring-1 focus:ring-(--primary)"
        />
      </div>
    );
  }

  return (
    <div>
      {label}
      <input
        type="text"
        value={jsonText(value ?? "")}
        onChange={(e) => onChange(e.target.value)}
        placeholder={param.description || param.name}
        aria-label={param.name}
        className="w-full rounded-sm border border-border bg-surface px-1.5 py-0.5 text-[11px] text-text focus:outline-hidden focus:ring-1 focus:ring-(--primary)"
      />
    </div>
  );
}
