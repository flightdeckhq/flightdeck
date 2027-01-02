import { useId } from "react";
import { AlertCircle } from "lucide-react";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { EventTypePill } from "@/components/facets/EventTypePill";
import {
  attachBadge,
  detailLineClass,
  getBadge,
  getEventDetail,
  getSummaryRows,
  REDACTED_ERROR_MESSAGE,
  toolFailure,
} from "@/lib/events";
import { jsonText } from "@/lib/json-text";
import { getProvider } from "@/lib/models";
import { cn } from "@/lib/utils";
import { SyntaxJson } from "@/components/ui/syntax-json";
import type { AgentEvent } from "@/lib/types";
import { ErrorEventDetails } from "./ErrorEventDetails";
import { PolicyEventDetails } from "./PolicyEventDetails";
import { EmbeddingsContentViewer } from "./EmbeddingsContentViewer";
import { SignalContentViewer } from "./SignalContentViewer";
import { MCPEventDetails, isMCPEvent } from "./MCPEventDetails";

/**
 * Per-event row used by both the SessionDrawer's Timeline tab AND
 * the Sub-agents tab's inline expansion. Lifted from SessionDrawer
 * so the two surfaces render with byte-identical fidelity — same
 * type-coloured badge, same error indicator, same streaming
 * pill, same provider-logo + detail string, same expand-into-
 * ExpandedEvent on click.
 *
 * The Sub-agents tab's inline mini-timeline must match Timeline-tab
 * fidelity exactly — pre-extraction the
 * mini-timeline used a simpler ``EventDetail`` primitive that
 * dropped the colour pills, streaming badges, and provider logos,
 * which read as a degraded second-class rendering. Sharing the
 * exact same row component closes that gap and means future row-
 * shape changes (new event types, etc.) land in
 * both places without manual sync.
 */
export interface EventRowProps {
  event: AgentEvent;
  /** The event is a re-attaching session_start (see
   *  ``attachmentStartIds`` in lib/events.ts): it shows the ATTACH
   *  badge in place of its event-type pill. */
  isAttachment?: boolean;
  isExpanded: boolean;
  onToggleExpand: (id: string) => void;
  onViewPrompts?: (eventId: string) => void;
  onOpenDetail?: (event: AgentEvent) => void;
}

export function EventRow({
  event,
  isAttachment = false,
  isExpanded,
  onToggleExpand,
  onViewPrompts,
  onOpenDetail,
}: EventRowProps) {
  const badge = isAttachment ? attachBadge : getBadge(event.event_type);
  const detail = getEventDetail(event);
  const detailsId = useId();
  return (
    <div>
      <button
        type="button"
        className={cn(
          "flex w-full cursor-pointer items-center gap-2 px-3 text-left transition-colors hover:bg-surface-hover",
          // A browser does not let the mouse select a button's text by
          // itself; a row's line is worth copying.
          "select-text",
          "focus-visible:outline-solid focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-(--accent)",
          // A signal's line may take more than one (see detailLineClass).
          event.event_type === "session_signal" ? "min-h-8 py-1" : "h-8",
        )}
        style={{ borderBottom: "1px solid var(--border-subtle)" }}
        onClick={() => onToggleExpand(event.id)}
        aria-expanded={isExpanded}
        // Names the details only while they are on the page.
        aria-controls={isExpanded ? detailsId : undefined}
        // Generic ``event-row`` testid stays for the existing E2E
        // suite. New per-type testids pin a
        // specific shape so T14/T15/T16 can locate exactly the
        // row they assert against — e.g. ``embeddings-event-row-
        // <id>``. Type-specific id sits alongside the generic via
        // data-event-type so both selectors keep working.
        data-testid={
          event.event_type === "embeddings"
            ? `embeddings-event-row-${event.id}`
            : event.event_type === "llm_error"
              ? `error-event-row-${event.id}`
              : event.event_type === "policy_warn" ||
                  event.event_type === "policy_degrade" ||
                  event.event_type === "policy_block"
                ? `policy-event-row-${event.id}`
                : isMCPEvent(event.event_type)
                  ? `mcp-event-row-${event.id}`
                  : "event-row"
        }
        data-event-type={event.event_type}
        data-event-id={event.id}
      >
        {isAttachment ? (
          // The attachment-marker pill is inlined rather than reusing
          // <EventTypePill>: TooltipTrigger asChild needs a real
          // ref-forwarding DOM node, and this pill renders the
          // re-attachment `attachBadge` rather than getBadge(event_type).
          // The pill shape is kept byte-identical to EventTypePill on
          // purpose so the run-drawer event-row pill slot is uniform.
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <span
                  className="flex h-[18px] min-w-[88px] shrink-0 items-center justify-center whitespace-nowrap rounded-sm px-2 font-mono text-[10px] font-semibold uppercase"
                  style={{
                    background: `color-mix(in srgb, ${badge.cssVar} 15%, transparent)`,
                    color: badge.textVar,
                    border: `1px solid color-mix(in srgb, ${badge.cssVar} 30%, transparent)`,
                    borderRadius: 3,
                  }}
                  data-testid="event-type-pill"
                  data-event-type={event.event_type}
                >
                  {badge.label}
                </span>
              </TooltipTrigger>
              <TooltipContent>
                Agent re-attached with the same session ID
              </TooltipContent>
            </Tooltip>
          </TooltipProvider>
        ) : (
          <EventTypePill eventType={event.event_type} />
        )}
        <EventErrorIndicator event={event} />
        {/* A line longer than its room gives way itself, with an ellipsis:
            the logo and the streaming pill beside it keep their size. */}
        <span
          className="flex-1 min-w-0 text-[13px] flex items-center gap-1"
          style={{ color: "var(--text)" }}
          title={detail}
        >
          {(event.event_type === "post_call" ||
            event.event_type === "pre_call") &&
            event.model && (
              <ProviderLogo provider={getProvider(event.model)} size={12} className="shrink-0" />
            )}
          <span className={detailLineClass(event.event_type)} data-testid="event-row-detail">
            {detail}
          </span>
          <StreamingPill event={event} />
        </span>
        <span
          className="w-[72px] shrink-0 text-right font-mono text-[11px]"
          style={{ color: "var(--muted-text)" }}
        >
          {new Date(event.occurred_at).toLocaleTimeString()}
        </span>
      </button>
      {isExpanded && (
        <ExpandedEvent
          id={detailsId}
          event={event}
          onViewPrompts={
            // A signal's text renders inline below; the Prompts tab
            // lists LLM calls only.
            event.has_content && onViewPrompts && event.event_type !== "session_signal"
              ? () => onViewPrompts(event.id)
              : undefined
          }
          onOpenDetail={onOpenDetail ? () => onOpenDetail(event) : undefined}
        />
      )}
    </div>
  );
}

/**
 * Small inline error indicator rendered between the badge and the
 * detail text on a failed row: an MCP event whose ``payload.error`` is
 * populated, or a failed ``tool_call`` (``toolFailure``). Without it an
 * operator scanning the event feed cannot tell a failed call from a
 * successful one without expanding the row.
 *
 * Renders nothing for any other event, when there's no error field, or
 * when ``payload`` is missing.
 */
export function EventErrorIndicator({ event }: { event: AgentEvent }) {
  const mcp = isMCPEvent(event.event_type);
  const err: unknown = mcp ? event.payload?.error : toolFailure(event);
  if (err == null) return null;
  const fallback = mcp ? "MCP call failed" : "Tool call failed";
  // With capture off the stored message is the redaction marker, which
  // tells the operator nothing; the error class (or type) still does.
  const errMessage = (err as { message?: string }).message;
  const message =
    typeof err === "string"
      ? err
      : typeof err === "object"
        ? jsonText(
            (errMessage !== REDACTED_ERROR_MESSAGE && errMessage) ||
              (err as { error_class?: string }).error_class ||
              (err as { error_type?: string }).error_type ||
              fallback,
          )
        : fallback;
  const testId = mcp
    ? `mcp-error-indicator-${event.id}`
    : `tool-error-indicator-${event.id}`;
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            data-testid={testId}
            aria-label={`${mcp ? "MCP" : "Tool"} call failed: ${message}`}
            className="inline-flex shrink-0 items-center justify-center"
            style={{ color: "var(--event-error)" }}
          >
            <AlertCircle size={12} strokeWidth={2.5} />
          </span>
        </TooltipTrigger>
        <TooltipContent>{`Failed: ${message}`}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/**
 * Inline ``STREAM`` / ``ABORTED`` pill rendered alongside
 * the row's detail text for any post_call event whose payload
 * carries the streaming sub-object. ``STREAM`` for completed
 * streams; ``ABORTED`` (red) when ``final_outcome === "aborted"``.
 * Title attribute carries chunks/p50/p95/max_gap (and
 * abort_reason on aborted) so a hover reveals the per-chunk
 * latency summary.
 *
 * Renders nothing when ``payload.streaming`` is absent.
 */
export function StreamingPill({ event }: { event: AgentEvent }) {
  const stream = event.payload?.streaming;
  if (!stream) return null;
  const aborted = stream.final_outcome === "aborted";
  const ic = stream.inter_chunk_ms;
  const titleParts: string[] = [];
  if (stream.ttft_ms != null) titleParts.push(`ttft=${stream.ttft_ms}ms`);
  if (stream.chunk_count != null) titleParts.push(`chunks=${stream.chunk_count}`);
  if (ic) {
    titleParts.push(`p50=${ic.p50}ms`);
    titleParts.push(`p95=${ic.p95}ms`);
    titleParts.push(`max_gap=${ic.max}ms`);
  }
  if (aborted && stream.abort_reason) {
    titleParts.push(`abort_reason=${stream.abort_reason}`);
  }
  const title = titleParts.join(" · ");
  // The hue tints the badge and draws its border; the label takes the
  // hue's badge text shade, as every event-type badge's does.
  const colorVar = aborted ? "var(--event-error)" : "var(--event-llm)";
  const textVar = aborted ? "var(--danger-badge-text)" : "var(--event-llm-badge-text)";
  const label = aborted ? "ABORTED" : "STREAM";
  return (
    <span
      data-testid={
        aborted ? `stream-aborted-${event.id}` : `stream-badge-${event.id}`
      }
      title={title}
      className="ml-1 inline-flex h-[16px] shrink-0 items-center rounded-sm font-mono text-[9px] font-semibold uppercase"
      style={{
        padding: "0 5px",
        background: `color-mix(in srgb, ${colorVar} 15%, transparent)`,
        color: textVar,
        border: `1px solid color-mix(in srgb, ${colorVar} 30%, transparent)`,
        borderRadius: 3,
        letterSpacing: "0.04em",
      }}
    >
      {label}
    </span>
  );
}

/**
 * Expanded event body shown below an EventRow when the user clicks
 * the row. Renders the standard summary rows + type-specific
 * details (errors, policy events, embeddings content, MCP details)
 * + the raw payload JSON. Same component the SessionDrawer's
 * Timeline tab uses.
 */
export function ExpandedEvent({
  id,
  event,
  onViewPrompts,
  onOpenDetail,
}: {
  /** The element's id, for the row that says it controls it. */
  id?: string;
  event: AgentEvent;
  onViewPrompts?: () => void;
  onOpenDetail?: () => void;
}) {
  const summaryRows = getSummaryRows(event);
  const payload = {
    id: event.id,
    event_type: event.event_type,
    model: event.model,
    tokens_input: event.tokens_input,
    tokens_output: event.tokens_output,
    tokens_total: event.tokens_total,
    latency_ms: event.latency_ms,
    tool_name: event.tool_name,
    has_content: event.has_content,
    occurred_at: event.occurred_at,
  };
  const errorPayload =
    event.event_type === "llm_error" &&
    event.payload?.error &&
    typeof event.payload.error !== "string"
      ? event.payload.error
      : null;
  return (
    <div
      id={id}
      className="px-3 py-2.5"
      style={{
        background: "var(--bg)",
        borderBottom: "1px solid var(--border-subtle)",
      }}
    >
      <div className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
        {summaryRows.map(([key, val]) => (
          <div key={key} className="contents">
            <span
              className="text-[11px]"
              style={{ color: "var(--muted-text)" }}
            >
              {key}
            </span>
            <span
              className="font-mono text-xs"
              style={{ color: "var(--text)" }}
            >
              {val}
            </span>
          </div>
        ))}
      </div>
      {errorPayload && (
        <ErrorEventDetails error={errorPayload} eventId={event.id} />
      )}
      {(event.event_type === "policy_warn" ||
        event.event_type === "policy_degrade" ||
        event.event_type === "policy_block") && (
        <PolicyEventDetails event={event} />
      )}
      {event.event_type === "embeddings" && (
        <EmbeddingsContentViewer
          eventId={event.id}
          hasContent={event.has_content}
        />
      )}
      {event.event_type === "session_signal" && event.has_content && (
        <SignalContentViewer eventId={event.id} hasContent />
      )}
      {isMCPEvent(event.event_type) && <MCPEventDetails event={event} />}
      <div
        className="my-2"
        style={{ borderTop: "1px solid var(--border-subtle)" }}
      />
      <SyntaxJson data={payload} />
      <div className="mt-2 flex items-center gap-3">
        {onViewPrompts && (
          <button
            className="text-xs"
            style={{ color: "var(--accent)" }}
            onClick={(e) => {
              e.stopPropagation();
              onViewPrompts();
            }}
          >
            View Prompts →
          </button>
        )}
        {onOpenDetail && (
          <button
            className="text-[11px]"
            style={{ color: "var(--accent)" }}
            onClick={(e) => {
              e.stopPropagation();
              onOpenDetail();
            }}
            data-testid="open-full-detail"
          >
            Open full detail →
          </button>
        )}
      </div>
    </div>
  );
}
