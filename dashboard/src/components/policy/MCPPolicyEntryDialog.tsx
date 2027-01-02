import { useMemo, useRef, useState } from "react";

import { useKeyedFetch, useShownKey } from "@/hooks/useKeyedFetch";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { InfoIcon } from "@/components/ui/info-icon";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { resolveMCPPolicy } from "@/lib/api";
import type {
  MCPPolicyEntry,
  MCPPolicyMutationEntry,
  MCPPolicyResolveResult,
} from "@/lib/types";

export type EnforcementValue = "warn" | "block" | "interactive" | "none";

export interface MCPPolicyEntryDialogProps {
  open: boolean;
  /** undefined → add. defined → edit. */
  initial?: MCPPolicyEntry;
  /** flavor scope for the resolve preview; null → resolve against global. */
  flavor: string | null;
  onClose: () => void;
  onSave: (mutation: MCPPolicyMutationEntry) => Promise<void>;
}

const RESOLVE_DEBOUNCE_MS = 300;

const inputClass =
  "h-9 w-full rounded-md border bg-(--bg-elevated) px-3 py-1 text-sm outline-hidden transition-colors focus:border-(--accent)";

/** The Decision and Enforcement selects take the text fields' surface. */
const selectTriggerClass = "w-full bg-(--bg-elevated)";

/**
 * Add / edit dialog for an MCP policy entry. While the operator
 * types into the URL or Name fields, the dialog fires a debounced
 * (300ms) ``GET /v1/mcp-policies/
 * resolve`` and renders the server's authoritative decision in a
 * preview pill alongside the canonical fingerprint that will be
 * stored. This is the operator's loop-closer: they see exactly what
 * the policy will say about this server before committing the
 * mutation.
 *
 * Mutations are submitted as a single ``MCPPolicyMutationEntry`` to
 * the parent; the parent bundles the change with the rest of the
 * draft and PUTs the whole policy (replace semantics).
 */
export function MCPPolicyEntryDialog({
  open,
  initial,
  flavor,
  onClose,
  onSave,
}: MCPPolicyEntryDialogProps) {
  const [serverUrl, setServerUrl] = useState("");
  const [serverName, setServerName] = useState("");
  const [entryKind, setEntryKind] = useState<"allow" | "deny">("allow");
  const [enforcement, setEnforcement] = useState<EnforcementValue>("none");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  // B4: defer validation errors until the operator has actually
  // attempted to submit. Showing the red "Server URL is required"
  // list the instant the dialog opens reads as "the form is broken"
  // before the user has typed anything.
  const [submitAttempted, setSubmitAttempted] = useState(false);

  // Focus-on-mount target for ``onOpenAutoFocus``.
  // Radix Dialog's default focus-trap targets the first focusable
  // inside DialogContent. The URL field's neighbouring InfoIcon
  // button used to win that race, which auto-opened its tooltip on
  // dialog mount. Pointing focus at the URL <input> keeps the
  // dialog opening with the cursor where typing should land.
  const urlInputRef = useRef<HTMLInputElement | null>(null);

  // Reset every time the dialog opens, or opens with a new
  // ``initial``. Adjusted during render, keyed on both.
  const [resetFor, setResetFor] = useState<{ open: boolean; initial: typeof initial }>({
    open: false,
    initial: undefined,
  });
  if (open !== resetFor.open || initial !== resetFor.initial) {
    setResetFor({ open, initial });
    if (open) {
      setServerUrl(initial?.server_url ?? "");
      setServerName(initial?.server_name ?? "");
      setEntryKind(initial?.entry_kind ?? "allow");
      setEnforcement((initial?.enforcement as EnforcementValue | null) ?? "none");
      setError(null);
      setSubmitAttempted(false);
    }
  }

  const debouncedUrl = useDebouncedValue(serverUrl, RESOLVE_DEBOUNCE_MS);
  const debouncedName = useDebouncedValue(serverName, RESOLVE_DEBOUNCE_MS);

  // Resolve preview for the debounced URL + name while the dialog is
  // open. The previous preview stays while the next one loads; a
  // failure or an emptied field clears it.
  const resolveUrl = debouncedUrl.trim();
  const resolveName = debouncedName.trim();
  const resolveKey =
    open && resolveUrl && resolveName ? JSON.stringify([flavor ?? null, resolveUrl, resolveName]) : null;
  const resolve = useKeyedFetch(resolveKey, () =>
    resolveMCPPolicy({
      flavor: flavor ?? undefined,
      server_url: resolveUrl,
      server_name: resolveName,
    }),
  );
  const resolveShownKey = useShownKey(resolveKey, resolve);
  const resolveResult: MCPPolicyResolveResult | null =
    resolveShownKey === null ? null : (resolve.data ?? null);
  const resolveError =
    resolve.error === null
      ? null
      : resolve.error instanceof Error
        ? resolve.error.message
        : "Resolve preview failed";
  const resolving = resolve.loading;


  const validation = useMemo(() => validate(serverUrl, serverName), [
    serverUrl,
    serverName,
  ]);

  async function handleSubmit(ev: React.FormEvent) {
    ev.preventDefault();
    setSubmitAttempted(true);
    if (validation.length > 0) return;
    setSaving(true);
    setError(null);
    try {
      await onSave({
        server_url: serverUrl.trim(),
        server_name: serverName.trim(),
        entry_kind: entryKind,
        enforcement: enforcement === "none" ? null : enforcement,
      });
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save entry");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
    >
      <DialogContent
        className="w-full max-w-lg"
        onOpenAutoFocus={(e) => {
          // Prevent the focus-trap from landing on
          // the URL field's InfoIcon button (which would auto-open
          // its tooltip via Radix Tooltip's focus trigger). Manual
          // ref-focus the URL input instead. requestAnimationFrame
          // gives the input time to mount before we focus it.
          e.preventDefault();
          requestAnimationFrame(() => urlInputRef.current?.focus());
        }}
      >
        <TooltipProvider>
          <DialogTitle data-testid="mcp-policy-entry-dialog-title">
            {initial ? "Edit entry" : "Add entry"}
          </DialogTitle>

          <form onSubmit={handleSubmit} className="mt-4 space-y-4">
          <div>
            <div className="mb-1 flex items-center gap-2">
              <label
                htmlFor="mcp-policy-entry-url"
                className="block text-xs font-medium"
                style={{ color: "var(--text)" }}
              >
                Server URL
              </label>
              <InfoIcon
                ariaLabel="Server URL help"
                testId="mcp-policy-entry-url-tooltip-trigger"
                content={
                  <>
                    The URL the agent uses to reach the MCP server.
                    Examples:
                    <ul className="mt-1 list-disc pl-4">
                      <li>
                        <code className="rounded-sm bg-(--bg-elevated) px-1 py-0.5 font-mono text-[10px]">
                          https://mcp.example.com/sse
                        </code>{" "}
                        (HTTP-based)
                      </li>
                      <li>
                        <code className="rounded-sm bg-(--bg-elevated) px-1 py-0.5 font-mono text-[10px]">
                          stdio:///usr/local/bin/mcp-server
                        </code>{" "}
                        (local binary)
                      </li>
                    </ul>
                    For stdio: prefix with{" "}
                    <code className="rounded-sm bg-(--bg-elevated) px-1 py-0.5 font-mono text-[10px]">
                      stdio://
                    </code>{" "}
                    and include the binary path. The system normalizes
                    the URL before storing it.
                  </>
                }
              />
            </div>
            <input
              id="mcp-policy-entry-url"
              ref={urlInputRef}
              type="text"
              value={serverUrl}
              onChange={(e) => setServerUrl(e.target.value)}
              placeholder="https://mcp.example.com/sse OR stdio:///path/to/server-binary"
              autoComplete="off"
              className={inputClass}
              style={{
                borderColor: "var(--border)",
                color: "var(--text)",
              }}
              data-testid="mcp-policy-entry-url"
              required
            />
            <p
              className="mt-1 text-[11px]"
              style={{ color: "var(--text-muted)" }}
            >
              The URL the agent uses to reach the MCP server. HTTP /
              WebSocket: full URL with scheme and host. Stdio: the{" "}
              <code className="rounded-sm bg-(--bg-elevated) px-1 py-0.5 font-mono text-[10px]">
                stdio://
              </code>
              {" "}prefix + binary path and args (mirrors the
              {" "}
              <code className="rounded-sm bg-(--bg-elevated) px-1 py-0.5 font-mono text-[10px]">
                .mcp.json
              </code>
              {" "}declaration).
            </p>
          </div>

          <div>
            <div className="mb-1 flex items-center gap-2">
              <label
                htmlFor="mcp-policy-entry-name"
                className="block text-xs font-medium"
                style={{ color: "var(--text)" }}
              >
                Server name
              </label>
              <InfoIcon
                ariaLabel="Server name help"
                testId="mcp-policy-entry-name-tooltip-trigger"
                content={
                  <>
                    A short identifier the operator + agent share. Use
                    the same name your{" "}
                    <code className="rounded-sm bg-(--bg-elevated) px-1 py-0.5 font-mono text-[10px]">
                      .mcp.json
                    </code>{" "}
                    declares (e.g. filesystem, github, slack). Name and
                    URL together identify the server.
                  </>
                }
              />
            </div>
            <input
              id="mcp-policy-entry-name"
              type="text"
              value={serverName}
              onChange={(e) => setServerName(e.target.value)}
              placeholder="filesystem"
              autoComplete="off"
              className={inputClass}
              style={{
                borderColor: "var(--border)",
                color: "var(--text)",
              }}
              data-testid="mcp-policy-entry-name"
              required
            />
            <p
              className="mt-1 text-[11px]"
              style={{ color: "var(--text-muted)" }}
            >
              Human-readable identifier declared by the MCP server, for
              display. The entry matches on the server URL, whatever name
              the server reports.
            </p>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <div className="mb-1 flex items-center gap-2">
                <label
                  className="block text-xs font-medium"
                  style={{ color: "var(--text)" }}
                >
                  Decision
                </label>
                <InfoIcon
                  ariaLabel="Decision help"
                  testId="mcp-policy-entry-kind-tooltip-trigger"
                  content={
                    <>
                      <strong>Allow:</strong> this server is permitted
                      by the policy.{" "}
                      <strong>Deny:</strong> this server is blocked by
                      the policy.
                    </>
                  }
                />
              </div>
              <Select
                value={entryKind}
                onValueChange={(v) => setEntryKind(v as "allow" | "deny")}
              >
                <SelectTrigger
                  className={selectTriggerClass}
                  data-testid="mcp-policy-entry-kind"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="allow">Allow</SelectItem>
                  <SelectItem value="deny">Deny</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div>
              <div className="mb-1 flex items-center gap-2">
                <label
                  className="block text-xs font-medium"
                  style={{ color: "var(--text)" }}
                >
                  Enforcement
                </label>
                <InfoIcon
                  ariaLabel="Enforcement help"
                  testId="mcp-policy-entry-enforcement-tooltip-trigger"
                  content={
                    <>
                      How the policy decision is delivered to the agent.
                      <ul className="mt-1 list-disc pl-4">
                        <li>
                          <strong>Default:</strong> use the policy's
                          default for this Allow / Deny kind
                        </li>
                        <li>
                          <strong>Warn:</strong> emit an audit event
                          but proceed
                        </li>
                        <li>
                          <strong>Block:</strong> emit an audit event
                          and stop the call
                        </li>
                        <li>
                          <strong>Interactive:</strong> prompt the user
                          (Claude Code plugin only)
                        </li>
                      </ul>
                    </>
                  }
                />
              </div>
              <Select
                value={enforcement}
                onValueChange={(v) => setEnforcement(v as EnforcementValue)}
              >
                <SelectTrigger
                  className={selectTriggerClass}
                  data-testid="mcp-policy-entry-enforcement"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">Default for this kind</SelectItem>
                  <SelectItem value="warn">Warn</SelectItem>
                  <SelectItem value="block">Block</SelectItem>
                  <SelectItem value="interactive">Interactive</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>

          <ResolvePreview
            url={debouncedUrl}
            name={debouncedName}
            resolving={resolving}
            result={resolveResult}
            error={resolveError}
          />

          {submitAttempted && validation.length > 0 ? (
            <ul
              className="rounded-md border px-3 py-2 text-xs"
              style={{
                borderColor: "var(--danger)",
                background:
                  "color-mix(in srgb, var(--danger) 10%, transparent)",
                color: "var(--danger)",
              }}
              data-testid="mcp-policy-entry-validation"
            >
              {validation.map((v) => (
                <li key={v}>{v}</li>
              ))}
            </ul>
          ) : null}

          {error ? (
            <div
              className="rounded-md border px-3 py-2 text-xs"
              style={{
                borderColor: "var(--danger)",
                background:
                  "color-mix(in srgb, var(--danger) 10%, transparent)",
                color: "var(--danger)",
              }}
              data-testid="mcp-policy-entry-error"
            >
              {error}
            </div>
          ) : null}

          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button
              type="submit"
              disabled={saving || (submitAttempted && validation.length > 0)}
              data-testid="mcp-policy-entry-submit"
            >
              {saving ? "Saving…" : initial ? "Update entry" : "Add entry"}
            </Button>
          </div>
          </form>
        </TooltipProvider>
      </DialogContent>
    </Dialog>
  );
}

function ResolvePreview({
  url,
  name,
  resolving,
  result,
  error,
}: {
  url: string;
  name: string;
  resolving: boolean;
  result: MCPPolicyResolveResult | null;
  error: string | null;
}) {
  const empty = !url.trim() || !name.trim();
  if (empty) {
    return (
      <div
        className="rounded-md border px-3 py-2 text-[11px]"
        style={{
          borderColor: "var(--border)",
          background: "var(--bg-elevated)",
          color: "var(--text-muted)",
        }}
        data-testid="mcp-policy-entry-resolve-empty"
      >
        Live preview will appear after you fill URL and Name.
      </div>
    );
  }

  return (
    <div
      className="rounded-md border px-3 py-2 text-xs"
      style={{
        borderColor: "var(--border)",
        background: "var(--bg-elevated)",
      }}
      data-testid="mcp-policy-entry-resolve"
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <span
            className="text-[10px] font-semibold uppercase tracking-wide"
            style={{ color: "var(--text-muted)" }}
          >
            Live preview
          </span>
          {resolving ? (
            <span
              className="text-[10px]"
              style={{ color: "var(--text-muted)" }}
            >
              resolving…
            </span>
          ) : null}
        </div>
        {result ? (
          <DecisionPreviewPill decision={result.decision} />
        ) : null}
      </div>

      {error ? (
        <p
          className="mt-1 text-[11px]"
          style={{ color: "var(--danger)" }}
        >
          {error}
        </p>
      ) : result ? (
        <dl className="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-[11px]">
          <DT label="Source">{formatSource(result.decision_path)}</DT>
          <DT label="Scope">{result.scope}</DT>
          <DT label="Policy">
            <span className="font-mono">
              {result.policy_id.slice(0, 8)}…
            </span>
          </DT>
          <DT label="Fingerprint">
            <span className="font-mono">
              {result.fingerprint.slice(0, 16)}
            </span>
          </DT>
          {/* What an entry typed here is for: a credential in a command is
              not stored. */}
          <div className="col-span-2">
            <DT label="Address">
              <span
                className="break-all font-mono"
                data-testid="mcp-policy-entry-resolve-address"
              >
                {result.server_url}
              </span>
            </DT>
          </div>
        </dl>
      ) : !resolving ? (
        <p
          className="mt-1 text-[11px]"
          style={{ color: "var(--text-muted)" }}
        >
          Awaiting resolve…
        </p>
      ) : null}
    </div>
  );
}

function DT({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center gap-2">
      <dt
        className="min-w-20 text-[10px] uppercase tracking-wide"
        style={{ color: "var(--text-muted)" }}
      >
        {label}
      </dt>
      <dd style={{ color: "var(--text)" }}>{children}</dd>
    </div>
  );
}

function DecisionPreviewPill({
  decision,
}: {
  decision: MCPPolicyResolveResult["decision"];
}) {
  let bg: string;
  let fg: string;
  let label: string;

  if (decision === "allow") {
    label = "Allow";
    bg = "color-mix(in srgb, var(--success, #16a34a) 14%, transparent)";
    fg = "var(--success, #16a34a)";
  } else if (decision === "warn") {
    label = "Warn";
    bg = "color-mix(in srgb, var(--warning, #d97706) 14%, transparent)";
    fg = "var(--warning, #d97706)";
  } else {
    label = "Block";
    bg = "color-mix(in srgb, var(--danger) 14%, transparent)";
    fg = "var(--danger)";
  }

  return (
    <span
      className="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-semibold"
      style={{ borderColor: fg, background: bg, color: fg }}
      data-testid={`mcp-policy-entry-resolve-pill-${decision}`}
    >
      {label}
    </span>
  );
}

function formatSource(path: MCPPolicyResolveResult["decision_path"]): string {
  if (path === "flavor_entry") return "Flavor entry";
  if (path === "global_entry") return "Global entry";
  return "Mode default";
}

function validate(url: string, name: string): string[] {
  const errs: string[] = [];
  if (!url.trim()) errs.push("Server URL is required.");
  if (!name.trim()) errs.push("Server name is required.");
  return errs;
}
