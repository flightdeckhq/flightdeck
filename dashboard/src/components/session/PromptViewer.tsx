import { isValidElement, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useKeyedFetch } from "@/hooks/useKeyedFetch";
import { ChevronDown, ChevronRight } from "lucide-react";
import { fetchEventContent } from "@/lib/api";
import { getProvider } from "@/lib/models";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { SyntaxJson, TEXT_SAFE_SYNTAX_COLORS } from "@/components/ui/syntax-json";
import { ClientType } from "@/lib/agent-identity";
import {
  CUT_MARK,
  blockCutPointers,
  childPointer,
  describeCut,
  describeCuts,
  formatJsonPath,
  readCutJson,
  type JsonPath,
} from "@/lib/cut-json";
import { entryFor } from "@/lib/entry-for";
import { canIndent, compactJson, indentedJson, isPlainValue, valueText } from "@/lib/json-text";
import type { EventContent, OutputDimensions } from "@/lib/types";
import { EmbeddingsInput } from "./EmbeddingsContentViewer";

interface PromptViewerProps {
  eventId: string | null;
  /** The client that reported the event. On a Claude Code plugin row
   *  (``claude_code``) a tool result stored in the plugin's earlier cut
   *  form (JSON text cut mid-way, then "…") is read up to the cut; any
   *  other row's text is shown as stored. */
  clientType?: string | null;
  /** The event's type. A Gemini call's content gets the Gemini view;
   *  an embeddings event's, whatever its provider, gets the embeddings
   *  view (see EmbeddingsContent). */
  eventType?: string | null;
  /** An embeddings event's ``output_dimensions`` (its payload's count
   *  of vectors and dimension of each), which the embeddings view shows
   *  as the call's response: the sensor stores no response body for an
   *  embeddings call. */
  outputDimensions?: OutputDimensions | null;
}

/* ---- Role badge styles ----
 *
 * Backgrounds resolve via `color-mix(in srgb, <theme token> 15%,
 * transparent)` so the chip background re-tints with the active
 * theme. Borders follow the same pattern at 30% mix. The text takes
 * the hue's text-safe shade (themes.css's `-text` tokens), which reads
 * at 4.5:1 or better on that tint in both themes; the hue token itself
 * does not for every role.
 */

function roleChip(token: string, text: string): { bg: string; color: string; border: string } {
  return {
    bg: `color-mix(in srgb, ${token} 15%, transparent)`,
    color: text,
    border: `1px solid color-mix(in srgb, ${token} 30%, transparent)`,
  };
}

const roleBadgeStyles: Record<string, { bg: string; color: string; border: string }> = {
  system: roleChip("var(--text-muted)", "var(--muted-text)"),
  instructions: roleChip("var(--text-muted)", "var(--muted-text)"),
  user: roleChip("var(--event-llm)", "var(--event-llm-text)"),
  assistant: roleChip("var(--accent)", "var(--accent-text)"),
  tool: roleChip("var(--event-tool)", "var(--event-tool-text)"),
  tool_result: roleChip("var(--event-tool)", "var(--event-tool-text)"),
  function_call: roleChip("var(--event-tool)", "var(--event-tool-text)"),
  function_call_output: roleChip("var(--event-tool)", "var(--event-tool-text)"),
};

const defaultRoleBadge = roleChip("var(--text-muted)", "var(--muted-text)");

/* ---- Section header ---- */

function Section({
  title,
  count,
  children,
  defaultOpen = true,
}: {
  title: string;
  count?: number;
  children: React.ReactNode;
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);

  return (
    <div>
      <button
        type="button"
        aria-expanded={open}
        className="flex w-full items-center gap-2 py-2.5 text-[13px] font-semibold cursor-pointer"
        style={{ color: "var(--text)", borderBottom: "1px solid var(--border-subtle)" }}
        onClick={() => setOpen(!open)}
      >
        {open ? <ChevronDown size={14} style={{ color: "var(--text-muted)" }} /> : <ChevronRight size={14} style={{ color: "var(--text-muted)" }} />}
        {title}
        {count != null && <span className="text-xs font-normal" style={{ color: "var(--muted-text)" }}>({count})</span>}
      </button>
      {open && <div className="mt-2 mb-3">{children}</div>}
    </div>
  );
}

/* ---- Long lists ---- */

/** The entries of a list (messages, steps, tools, a message's parts) that are
 *  drawn at first, and how many each press of "Show more" adds. Chromium
 *  draws 200 one-line messages in a tenth of a second on a processor slowed
 *  to a quarter, as long as an answer to a click may take and still feel like
 *  one. Each is a box of its own, and an event holds more than ten thousand:
 *  12,000 kept the page from answering for six seconds there. */
export const ENTRIES_DRAWN = 200;

/** A list's entries, ENTRIES_DRAWN at first, then a button that draws as many
 *  more and says how many are left. Keyboard focus goes to the first entry it
 *  adds, which takes the button's place. Siblings of whatever is around them:
 *  the caller's element lays them out. */
function Entries<T>({
  of: items,
  noun,
  children,
}: {
  of: readonly T[];
  /** What the entries are, for the button: "messages". */
  noun: string;
  children: (item: T, index: number) => React.ReactNode;
}) {
  const [drawn, setDrawn] = useState(ENTRIES_DRAWN);
  // The entry before the button when it was pressed.
  const lastDrawn = useRef<Element | null>(null);
  useLayoutEffect(() => {
    const added = lastDrawn.current?.nextElementSibling;
    lastDrawn.current = null;
    if (!(added instanceof HTMLElement)) return;
    added.tabIndex = -1;
    added.focus({ preventScroll: true });
  }, [drawn]);
  const left = items.length - drawn;
  return (
    <>
      {(left > 0 ? items.slice(0, drawn) : items).map(children)}
      {left > 0 && (
        <button
          type="button"
          data-testid="show-more-entries"
          className="flex h-9 w-full cursor-pointer items-center justify-center rounded-md text-xs transition-colors hover:bg-surface-hover"
          style={{ color: "var(--accent-text)", border: "1px solid var(--border-subtle)" }}
          onClick={(e) => {
            lastDrawn.current = e.currentTarget.previousElementSibling;
            setDrawn(drawn + ENTRIES_DRAWN);
          }}
        >
          Show {Math.min(left, ENTRIES_DRAWN).toLocaleString()} more {noun} ({left.toLocaleString()} not shown)
        </button>
      )}
    </>
  );
}

/** A client's value drawn where a word or a sentence is expected: a plain
 *  value as React draws it, any other, which React would throw for, as its
 *  JSON. */
function drawnValue(value: unknown): React.ReactNode {
  return isPlainValue(value) ? (value as React.ReactNode) : compactJson(value);
}

/** The content's provider or model as stored: the server keeps both as
 *  text, and an object in either place would make the header throw. */
function storedText(value: string | null, fallback: string): string {
  return isPlainValue(value) ? (value ?? fallback) : compactJson(value);
}

/* ---- Role badge ---- */

/** A role's badge: ``role`` picks its colours from ``styles`` (the shared
 *  map unless a view passes its own) and ``label`` is its text (the role
 *  itself unless a view names it otherwise). */
function RoleBadge({
  role,
  styles = roleBadgeStyles,
  label = role,
}: {
  role: string;
  styles?: Record<string, { bg: string; color: string; border: string }>;
  label?: string;
}) {
  const style = entryFor(styles, role) ?? defaultRoleBadge;
  return (
    <span
      className="font-mono text-[10px] font-semibold uppercase"
      style={{
        background: style.bg,
        color: style.color,
        border: style.border,
        padding: "2px 8px",
        borderRadius: 4,
      }}
    >
      {label}
    </span>
  );
}

/* ---- Rendered / JSON per box ----
 *
 * Every box (system prompt, each message, each tool, the response)
 * carries its own toggle. Rendered shows the content for reading
 * (content blocks, tool cards, parts) and pretty-prints any JSON,
 * including a string that holds JSON; JSON shows the value exactly as
 * the provider received or returned it, as indented, highlighted JSON.
 */

type ViewMode = "rendered" | "json";

/** The views, in the toggle's order, and the label each is written with. */
const VIEW_MODES: readonly ViewMode[] = ["rendered", "json"];
const VIEW_LABELS: Record<ViewMode, string> = { rendered: "Rendered", json: "JSON" };

function ViewToggle({
  mode,
  onChange,
  testId,
  name,
}: {
  mode: ViewMode;
  onChange: (mode: ViewMode) => void;
  testId: string;
  name: string;
}) {
  return (
    <div className="flex gap-3" role="group" aria-label={`View for ${name}`} data-testid={`${testId}-toggle`}>
      {VIEW_MODES.map((m) => (
        <button
          key={m}
          type="button"
          aria-pressed={mode === m}
          data-testid={`${testId}-${m}`}
          className="px-1 py-0.5 text-[11px]"
          style={mode === m
            ? { color: "var(--text)", borderBottom: "1px solid var(--accent)" }
            : { color: "var(--muted-text)" }}
          onClick={() => onChange(m)}
        >
          {VIEW_LABELS[m]}
        </button>
      ))}
    </div>
  );
}

function ViewBox({
  raw,
  label,
  name,
  testId,
  children,
}: {
  raw: unknown;
  label?: React.ReactNode;
  /** What the box holds, for the toggle's accessible name. */
  name: string;
  testId: string;
  children: React.ReactNode;
}) {
  const [mode, setMode] = useState<ViewMode>("rendered");
  return (
    <div data-testid={testId} data-view={mode}>
      <div className="mb-1.5 flex items-center justify-between gap-2">
        <div className="min-w-0">{label}</div>
        <ViewToggle mode={mode} onChange={setMode} testId={testId} name={name} />
      </div>
      {mode === "rendered" ? (
        children
      ) : (
        <div
          data-testid={`${testId}-json-view`}
          className="rounded-md p-2.5"
          style={{ background: "var(--bg-elevated)" }}
        >
          {/* The JSON view wraps at the box's width rather than scrolling sideways. */}
          <SyntaxJson data={raw} wrap colors={TEXT_SAFE_SYNTAX_COLORS} />
        </div>
      )}
    </div>
  );
}

/** The parsed value of a string that holds a JSON object or array, else
 *  undefined; one nested too deeply to lay out is undefined too, so it is
 *  shown as written. */
export function parseJsonContainer(text: string): object | undefined {
  const trimmed = text.trim();
  if (!(trimmed.startsWith("{") || trimmed.startsWith("["))) return undefined;
  try {
    const parsed: unknown = JSON.parse(trimmed);
    return parsed !== null && typeof parsed === "object" && canIndent(parsed) ? parsed : undefined;
  } catch {
    return undefined;
  }
}

const textBoxStyle: React.CSSProperties = {
  background: "var(--bg-elevated)",
  fontSize: 13,
  lineHeight: 1.6,
  color: "var(--text)",
  whiteSpace: "pre-wrap",
  wordBreak: "break-word",
};

function JsonBox({ data }: { data: unknown }) {
  return (
    <div data-testid="pretty-json" className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)" }}>
      <SyntaxJson data={data} colors={TEXT_SAFE_SYNTAX_COLORS} />
    </div>
  );
}

/** Text as written, or pretty-printed JSON when the text is a JSON object or array. */
function TextOrJson({ text }: { text: string }) {
  const parsed = parseJsonContainer(text);
  if (parsed !== undefined) return <JsonBox data={parsed} />;
  return (
    <div className="rounded-md p-2.5" style={textBoxStyle}>
      {text}
    </div>
  );
}

/** A message's (or system prompt's) content: a string, or a list of content blocks. */
function MessageContent({ content }: { content: unknown }) {
  if (typeof content === "string") return <TextOrJson text={content} />;
  if (Array.isArray(content)) return <ContentBlocks blocks={content} />;
  if (content === null || content === undefined) {
    return <div className="text-xs" style={{ color: "var(--muted-text)" }}>(empty)</div>;
  }
  return <JsonBox data={content} />;
}

function BlockLabel({ children }: { children: React.ReactNode }) {
  return (
    <div className="mb-1 font-mono text-[10px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--muted-text)" }}>
      {children}
    </div>
  );
}

/** The mark under a content block that carries ``cache_control`` (an
 *  Anthropic cache breakpoint: the provider caches the prompt up to and
 *  including the block), in the provider's own terms, as the JSON view shows them:
 *  the field, its type and, when set, its ttl. The text is the whole
 *  mark; nothing more hides behind a hover. */
function CacheControlMark({ control }: { control: unknown }) {
  const parts = ["cache_control"];
  if (isPlainObject(control)) {
    if (typeof control.type === "string") parts.push(control.type);
    if (typeof control.ttl === "string") parts.push(control.ttl);
  }
  return (
    <div data-testid="content-block-cache-control" className="mt-1 flex justify-end">
      <span className="font-mono text-[10px] tracking-[0.04em]" style={{ color: "var(--text-secondary)" }}>
        {parts.join(" · ")}
      </span>
    </div>
  );
}

/** The most tool results drawn inside one another; one deeper shows as its
 *  JSON. A provider's result holds no result of its own and a framework's a
 *  few at most, and a page nested some thousands of boxes deep ends the
 *  browser's tab. */
const MAX_NESTED_RESULTS = 16;

/** Provider content blocks, each in the provider's own terms; a block
 *  that carries ``cache_control`` is marked under it, unless it is shown
 *  as its JSON (a block type the viewer does not know), which already
 *  shows the key. ``depth`` counts the tool results the blocks are in. */
function ContentBlocks({ blocks, depth = 0 }: { blocks: unknown[]; depth?: number }) {
  if (blocks.length === 0) {
    return <div className="text-xs" style={{ color: "var(--muted-text)" }}>(empty)</div>;
  }
  return (
    <div className="space-y-2">
      <Entries of={blocks} noun="blocks">
        {(raw, i) => {
          const block = contentBlock(raw, i, depth);
          const shownAsJson = isValidElement(block) && block.type === JsonBox;
          if (!isPlainObject(raw) || raw.cache_control == null || shownAsJson) return block;
          return (
            <div key={i} data-testid="content-block-cached">
              {block}
              <CacheControlMark control={raw.cache_control} />
            </div>
          );
        }}
      </Entries>
    </div>
  );
}

/** The name a tool call's box shows when the call names no tool. */
const UNNAMED_TOOL = "tool";

/** The name a call gives its tool: a text as sent, the ``name`` an object
 *  in its place holds, and any other value as its text or its JSON. Null
 *  when it gives none. */
function callName(name: unknown): string | null {
  if (typeof name === "string") return name || null;
  if (!hasStoredValue(name)) return null;
  if (isPlainObject(name) && typeof name.name === "string" && name.name) return name.name;
  return valueText(name);
}

/** What a call with nothing in its ``input`` says: an Anthropic
 *  ``tool_use`` block's field, and an OpenAI custom tool call's. */
const NO_INPUT = "(no input)";

/** What an OpenAI function call with nothing in its ``arguments`` says. */
const NO_ARGUMENTS = "(no arguments)";

/** One provider content block. */
function contentBlock(raw: unknown, i: number, depth: number): React.ReactNode {
  if (typeof raw === "string") return <TextOrJson key={i} text={raw} />;
  if (!isPlainObject(raw)) return <JsonBox key={i} data={raw} />;
  const type = typeof raw.type === "string" ? raw.type : "";
  if (type === "text" && typeof raw.text === "string") {
    return <TextOrJson key={i} text={raw.text} />;
  }
  if (type === "thinking" || type === "redacted_thinking") {
    const text = typeof raw.thinking === "string" ? raw.thinking : null;
    return (
      <div key={i} data-testid="content-block-thinking">
        <BlockLabel>{type.replace("_", " ")}</BlockLabel>
        {text != null ? (
          <div className="rounded-md p-2.5" style={{ ...textBoxStyle, color: "var(--text-secondary)" }}>{text}</div>
        ) : (
          <div className="text-xs" style={{ color: "var(--muted-text)" }}>(not shown)</div>
        )}
      </div>
    );
  }
  if (type === "tool_use" || type === "server_tool_use") {
    return <ToolUseBox key={i} name={callName(raw.name) ?? UNNAMED_TOOL} input={raw.input} />;
  }
  if (type === "tool_result" && depth < MAX_NESTED_RESULTS) {
    return (
      <div key={i}>
        <BlockLabel>tool result</BlockLabel>
        <ToolResultBlock block={raw} depth={depth} />
      </div>
    );
  }
  if (type === "image" || type === "document") {
    return (
      <div key={i} className="text-xs" style={{ color: "var(--muted-text)" }}>
        [{type}]
      </div>
    );
  }
  return <JsonBox key={i} data={raw} />;
}

/** A call the model made to a tool: the tool's name, then its input as
 *  labelled fields (an object), as written (any other value), or
 *  ``emptyText`` when it has none, in the provider's word for the field
 *  (NO_INPUT for an Anthropic ``tool_use`` block's ``input``). An
 *  Anthropic ``tool_use`` block and an OpenAI tool call both show in it. */
function ToolUseBox({
  name,
  input,
  emptyText = NO_INPUT,
}: {
  name: string;
  input: unknown;
  emptyText?: string;
}) {
  return (
    <div data-testid="content-block-tool-use" className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}>
      <div className="font-mono text-[13px] font-semibold" style={{ color: "var(--event-tool-text)" }}>{name}</div>
      {isPlainObject(input) && Object.keys(input).length > 0 ? (
        <div className="mt-2">
          <KeyValueList data={input} />
        </div>
      ) : input != null && !isPlainObject(input) ? (
        <div className="mt-2">
          <BlockValue value={input} />
        </div>
      ) : (
        <div className="mt-1 text-xs" style={{ color: "var(--muted-text)" }}>{emptyText}</div>
      )}
    </div>
  );
}

/* ---- OpenAI chat tool calls ----
 *
 * An OpenAI chat assistant message carries its calls beside its
 * ``content``: ``tool_calls`` (a ``function`` call, whose ``arguments``
 * is a JSON string, or a ``custom`` tool's call, whose ``input`` is
 * text) and the legacy ``function_call`` (``{name, arguments}``). A
 * tool's reply is a ``tool`` message naming its call's ``id`` in
 * ``tool_call_id``, or a legacy ``function`` message naming the
 * function. They render from the stored message as it is; nothing is
 * rewritten into another provider's shape (CLAUDE.md rule 20).
 */

/** What a tool call box shows for one OpenAI call (its name, its input
 *  and, in OpenAI's word for that field, what an empty one says), or the
 *  call itself when its type is not one the viewer knows. */
type ChatCall = { name: string; input: unknown; emptyText: string } | { unknown: unknown };

/** The tool an OpenAI ``tool_calls`` entry calls, or null when it names none. */
function chatToolCallName(call: Record<string, unknown>): string | null {
  const target =
    call.type === "custom" && isPlainObject(call.custom)
      ? call.custom
      : isPlainObject(call.function)
        ? call.function
        : null;
  return target ? callName(target.name) : null;
}

/** A function call's arguments: the JSON object its string holds (shown
 *  as fields), else the value as stored, which the box shows as JSON when
 *  it is a JSON array and as written otherwise. The model writes the
 *  string, so it can be cut short or malformed. */
function functionArguments(args: unknown): unknown {
  if (typeof args !== "string") return args;
  const parsed = parseJsonContainer(args);
  return isPlainObject(parsed) ? parsed : args;
}

/** A function call (a ``tool_calls`` entry's ``function``, or a legacy
 *  ``function_call``) as its box shows it. */
function functionCall(fn: Record<string, unknown>, name: string | null): ChatCall {
  return { name: name ?? UNNAMED_TOOL, input: functionArguments(fn.arguments), emptyText: NO_ARGUMENTS };
}

function chatToolCall(call: unknown): ChatCall {
  if (!isPlainObject(call)) return { unknown: call };
  const name = chatToolCallName(call);
  if (call.type === "custom" && isPlainObject(call.custom)) {
    return { name: name ?? UNNAMED_TOOL, input: call.custom.input, emptyText: NO_INPUT };
  }
  if (isPlainObject(call.function)) return functionCall(call.function, name);
  return { unknown: call };
}

/** A message's calls, in order: each ``tool_calls`` entry, then the
 *  legacy ``function_call``. A null field (an SDK message dumped whole
 *  carries both) holds none. */
function chatCallsOf(msg: Record<string, unknown>): ChatCall[] {
  const calls = Array.isArray(msg.tool_calls) ? msg.tool_calls.map(chatToolCall) : [];
  const legacy = msg.function_call;
  if (isPlainObject(legacy)) {
    calls.push(functionCall(legacy, callName(legacy.name)));
  }
  return calls;
}

function ChatCallBoxes({ calls }: { calls: ChatCall[] }) {
  return (
    <>
      {calls.map((call, i) =>
        "name" in call ? (
          <ToolUseBox key={i} name={call.name} input={call.input} emptyText={call.emptyText} />
        ) : (
          <JsonBox key={i} data={call.unknown} />
        ),
      )}
    </>
  );
}

/** Which call a tool reply answers: the called tool's name when the
 *  call is in view, and the call's id when the reply names one. */
export interface ToolReplyTarget {
  name: string | null;
  callId: string | null;
}

/** The call each tool reply in an OpenAI chat message list answers, by
 *  the reply's index: a ``tool`` message's ``tool_call_id`` is looked up
 *  among the calls of the assistant messages before it (the nearest one
 *  when an id repeats), and when the call is not there the message's
 *  own ``name`` (LangChain and some litellm paths send one) names the
 *  tool; a legacy ``function`` message names its own function. A
 *  message that is not a reply has no entry. */
export function chatToolReplies(messages: unknown): Map<number, ToolReplyTarget> {
  const replies = new Map<number, ToolReplyTarget>();
  if (!Array.isArray(messages)) return replies;
  const callNames = new Map<string, string>();
  messages.forEach((entry, i) => {
    if (!isPlainObject(entry)) return;
    if (entry.role === "assistant" && Array.isArray(entry.tool_calls)) {
      for (const call of entry.tool_calls) {
        if (!isPlainObject(call) || typeof call.id !== "string" || !call.id) continue;
        const name = chatToolCallName(call);
        // A later call that reuses an id and names no tool hides the earlier name.
        if (name) callNames.set(call.id, name);
        else callNames.delete(call.id);
      }
    } else if (entry.role === "tool") {
      const callId = typeof entry.tool_call_id === "string" && entry.tool_call_id ? entry.tool_call_id : null;
      replies.set(i, { name: (callId ? callNames.get(callId) : undefined) ?? callName(entry.name), callId });
    } else if (entry.role === "function") {
      replies.set(i, { name: callName(entry.name), callId: null });
    }
  });
  return replies;
}

/** The most of a call id a reply's label shows, when the call it
 *  answers is not in view: OpenAI's ids are ``call_`` and 24 more
 *  characters, and the first 16 tell a list's calls apart and fit
 *  beside the label in the narrowest drawer. The JSON view shows the whole id. */
const REPLY_CALL_ID_SHOWN_CHARS = 16;

function shortCallId(id: string): string {
  return id.length > REPLY_CALL_ID_SHOWN_CHARS ? `${id.slice(0, REPLY_CALL_ID_SHOWN_CHARS)}…` : id;
}

/** The end of a reply's ``tool result`` label: the tool's name, else
 *  the call's id, shortened; nothing when the reply names neither. In
 *  the label's monospace, not upper-cased, so it reads as the stored
 *  name or id; a long name wraps anywhere rather than past the box. */
function ReplyTarget({ target }: { target: ToolReplyTarget }) {
  const text = target.name ?? (target.callId ? shortCallId(target.callId) : null);
  if (text === null) return null;
  return (
    <>
      {" · "}
      <span
        data-testid="tool-reply-target"
        data-target={target.name ? "name" : "call-id"}
        className="normal-case tracking-normal"
        style={{ color: "var(--text-secondary)", overflowWrap: "anywhere" }}
      >
        {text}
      </span>
    </>
  );
}

/** A model's refusal, labelled ``refusal`` (OpenAI's word for it) above
 *  its text, apart from the answer text and never styled as an error:
 *  the model declined, nothing failed. A chat message's ``refusal``
 *  field and a Responses ``refusal`` content part both show in it. */
function RefusalBlock({ text, testId }: { text: string; testId: string }) {
  return (
    <div data-testid={testId}>
      <BlockLabel>refusal</BlockLabel>
      <TextOrJson text={text} />
    </div>
  );
}

/** An OpenAI chat assistant message's ``refusal`` (the model's text when
 *  it declines, given beside a null ``content``), or null when it has
 *  none: an SDK message dumped whole carries ``refusal: null``. */
function chatRefusal(msg: Record<string, unknown>): string | null {
  return typeof msg.refusal === "string" && msg.refusal.length > 0 ? msg.refusal : null;
}

/** A chat assistant message that carries a refusal: its content when it
 *  has any, the refusal, then its calls. */
function ChatRefusalBody({ msg, refusal, calls }: { msg: Record<string, unknown>; refusal: string; calls: ChatCall[] }) {
  return (
    <div className="space-y-2">
      {hasStoredValue(msg.content) && <MessageContent content={msg.content} />}
      <RefusalBlock text={refusal} testId="chat-refusal" />
      <ChatCallBoxes calls={calls} />
    </div>
  );
}

/** A chat message's content, and its tool activity when it has any: a
 *  reply is labelled ``tool result`` and the call it answers; calls
 *  show after the message's text, one box each. A message that carries
 *  a refusal shows it labelled. A message with none of these shows its
 *  content alone, as any message does. */
function ChatMessageBody({ msg, reply }: { msg: Record<string, unknown>; reply?: ToolReplyTarget }) {
  const calls = chatCallsOf(msg);
  const refusal = chatRefusal(msg);
  // Only an assistant message refuses, and only a tool or function
  // message is a reply, so a message is never both.
  if (refusal !== null && !reply) return <ChatRefusalBody msg={msg} refusal={refusal} calls={calls} />;
  if (calls.length === 0 && !reply) return <MessageContent content={msg.content} />;
  const content = calls.length === 0 || hasStoredValue(msg.content) ? <MessageContent content={msg.content} /> : null;
  const body =
    calls.length === 0 ? (
      content
    ) : (
      <div className="space-y-2">
        {content}
        <ChatCallBoxes calls={calls} />
      </div>
    );
  if (!reply) return body;
  return (
    <div data-testid="chat-tool-reply">
      <BlockLabel>
        tool result
        <ReplyTarget target={reply} />
      </BlockLabel>
      {body}
    </div>
  );
}

/* ---- Main component ---- */

export function PromptViewer({ eventId, clientType, eventType, outputDimensions }: PromptViewerProps) {
  // fetchEventContent resolves null for any failed fetch: a 404 (capture
  // off for the session) or any other error. Either way the viewer shows
  // the capture-disabled message. Only this event's result is shown.
  const contentFetch = useKeyedFetch<EventContent | null>(eventId || null, () =>
    fetchEventContent(eventId ?? ""),
  );
  const current = contentFetch.dataKey === eventId && contentFetch.error === null;
  const loading = contentFetch.loading;
  const notFound = current && contentFetch.data === null;
  const content: EventContent | null = current ? (contentFetch.data ?? null) : null;
  // The call each tool reply answers, found once per message list
  // rather than per message box.
  const chatMessages = content && content.provider !== OTEL_GENAI_PROVIDER ? content.messages : undefined;
  const toolReplies = useMemo(() => chatToolReplies(chatMessages), [chatMessages]);

  if (!eventId) return null;

  if (loading) {
    return (
      <div className="flex items-center justify-center py-8">
        <div className="h-4 w-4 animate-spin rounded-full border-2 border-current border-t-transparent" style={{ color: "var(--muted-text)" }} />
      </div>
    );
  }

  if (notFound) {
    return (
      <div className="px-4 py-8 text-center text-xs text-[var(--muted-text)]">
        Prompt capture is not enabled for this deployment.
      </div>
    );
  }

  if (!content) return null;

  if (eventType === EMBEDDINGS_EVENT_TYPE) {
    return <EmbeddingsContent content={content} eventId={eventId} outputDimensions={outputDimensions} />;
  }

  if (content.provider === OTEL_GENAI_PROVIDER) {
    return <OtelGenaiContent content={content} eventId={eventId} />;
  }

  if (isGeminiContent(content, eventType)) {
    return isInteractionContent(content) ? (
      <InteractionContent content={content} eventId={eventId} />
    ) : (
      <GeminiContent content={content} eventId={eventId} />
    );
  }

  const messages = Array.isArray(content.messages) ? content.messages : [];
  const provider = storedText(content.provider, "unknown");
  const model = valueText(content.model ?? "");
  // A tool call's content row (the sensor's tool_call, mcp_tool_call
  // and mcp_prompt_get, Claude Code's tool_call over OpenTelemetry)
  // keeps its arguments and result in tool_input / tool_output and
  // stores ``{}`` in the response column, which is not a response.
  const hasToolInput = content.tool_input != null;
  const hasToolOutput = content.tool_output != null;
  const responseIsToolPlaceholder =
    (hasToolInput || hasToolOutput) && isPlainObject(content.response) && Object.keys(content.response).length === 0;
  // A Responses call keeps its request as the API's own parameters:
  // ``instructions`` in the system slot and ``input`` verbatim, with no
  // ``messages``. Both are shown under the API's names.
  const responses = isResponsesContent(content);
  // A legacy completion (litellm ``text_completion``) keeps its
  // ``prompt`` verbatim in ``input``, with no ``messages``.
  const textCompletion = !responses && isTextCompletionContent(content);

  return (
    <div className="flex flex-col px-3 py-2">
      <ProviderHeader provider={provider} model={model} />

      {/* A Responses call's instructions and input */}
      {responses && content.system_prompt != null && (
        <Section title="Instructions">
          <ViewBox key={`${eventId}-instructions`} raw={content.system_prompt} name="the instructions" testId="prompt-box-instructions" label={<RoleBadge role="instructions" />}>
            <MessageContent content={content.system_prompt} />
          </ViewBox>
        </Section>
      )}

      {responses && content.input != null && <ResponsesInput input={content.input} eventId={eventId} />}

      {textCompletion && content.input != null && <CompletionPrompt prompt={content.input} eventId={eventId} />}

      {/* System prompt */}
      {!responses && content.system_prompt != null && (
        <Section title="System">
          <ViewBox key={`${eventId}-system`} raw={content.system_prompt} name="the system prompt" testId="prompt-box-system" label={<RoleBadge role="system" />}>
            <MessageContent content={content.system_prompt} />
          </ViewBox>
        </Section>
      )}

      {/* Messages */}
      {messages.length > 0 && (
        <Section title="Messages" count={messages.length}>
          <div className="space-y-2">
            <Entries key={`${eventId}-messages`} of={messages} noun="messages">
              {(entry: unknown, i: number) => {
                const msg: Record<string, unknown> = isPlainObject(entry) ? entry : { content: entry };
                const role = valueText(msg.role ?? `message_${i}`);
                return (
                  // Key is event-id-scoped so React doesn't re-use a longer
                  // event's DOM nodes (or a box's Rendered/JSON choice) when
                  // switching to a shorter event's messages list.
                  <ViewBox key={`${eventId}-msg-${i}`} raw={entry} name={`message ${i + 1} (${role})`} testId={`prompt-box-message-${i}`} label={<RoleBadge role={role} />}>
                    <ChatMessageBody msg={msg} reply={toolReplies.get(i)} />
                  </ViewBox>
                );
              }}
            </Entries>
          </div>
        </Section>
      )}

      <NotAList value={content.messages} title="Messages" eventId={eventId} />

      {/* Tools */}
      {content.tools != null && Array.isArray(content.tools) && content.tools.length > 0 && (
        <Section title="Tools" count={content.tools.length}>
          <div className="space-y-1.5">
            <Entries key={`${eventId}-tools`} of={content.tools} noun="tools">
              {(entry: unknown, i: number) => {
                const tool: Record<string, unknown> = isPlainObject(entry) ? entry : {};
                const fn = isPlainObject(tool.function) ? tool.function : {};
                // A Responses tool is flat ({type, name, description,
                // parameters}); a hosted one (web_search_preview, ...)
                // carries only its type, which names it.
                const name =
                  tool.name ?? fn.name ?? (responses && typeof tool.type === "string" ? tool.type : `tool_${i}`);
                // Plugin-captured tool_use calls carry { type, name, input }.
                // Prefer rendering the call (actual input values) when input
                // is present; otherwise fall back to the declaration path
                // (description + input_schema) used by LLM-request tool defs.
                const input = isPlainObject(tool.input) ? tool.input : null;
                const desc = input == null ? drawnValue(tool.description ?? fn.description) : null;
                const schema = input == null
                  ? (tool.input_schema ?? fn.parameters ?? (responses ? tool.parameters : null))
                  : null;
                const properties = isPlainObject(schema) ? (schema.properties ?? null) : null;
                const props = isPlainObject(properties) ? properties : null;
                // Properties that are no object name no parameter: shown as sent.
                const otherProperties = props === null && hasStoredValue(properties)
                  ? (typeof properties === "string" ? properties : compactJson(properties))
                  : null;

                return (
                  <ViewBox
                    key={`${eventId}-tool-${i}`}
                    raw={entry}
                    name={`tool ${valueText(name)}`}
                    testId={`prompt-box-tool-${i}`}
                    label={<span className="font-mono text-[13px] font-semibold" style={{ color: "var(--event-tool-text)" }}>{drawnValue(name)}</span>}
                  >
                  <div className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}>
                    {input != null && Object.keys(input).length > 0 && (
                      <div className="mt-2" data-testid="tool-use-input">
                        <ToolInputFields input={input} pointers={blockCutPointers(tool)} />
                      </div>
                    )}
                    {desc && <div className="mt-1 text-xs" style={{ color: "var(--text-secondary)" }}>{desc}</div>}
                    {props && Object.keys(props).length > 0 && (
                      <>
                        <div className="mt-2 text-[10px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--muted-text)" }}>Parameters</div>
                        <div className="mt-1 space-y-0.5">
                          {Object.entries(props).map(([propName, propDef]) => (
                            <div key={propName} className="flex items-center gap-2 font-mono text-xs">
                              <span className="font-medium" style={{ color: "var(--text)" }}>{propName}</span>
                              <span style={{ color: "var(--muted-text)" }}>·</span>
                              <span style={{ color: "var(--muted-text)" }}>{parameterType(propDef)}</span>
                            </div>
                          ))}
                        </div>
                      </>
                    )}
                    {otherProperties !== null && (
                      <div className="mt-1 font-mono text-xs" style={{ color: "var(--muted-text)", overflowWrap: "anywhere" }}>
                        {otherProperties}
                      </div>
                    )}
                    {input == null && !desc && otherProperties === null && !(props && Object.keys(props).length > 0) && (
                      <div className="text-xs" style={{ color: "var(--muted-text)" }}>(no input)</div>
                    )}
                  </div>
                  </ViewBox>
                );
              }}
            </Entries>
          </div>
        </Section>
      )}

      <NotAList value={content.tools} title="Tools" eventId={eventId} />

      {/* Response */}
      {content.response != null && !responseIsToolPlaceholder && (
        <Section title="Response">
          <ViewBox key={`${eventId}-response`} raw={content.response} name="the response" testId="prompt-box-response">
            <RenderedResponse
              response={content.response}
              provider={provider}
              pluginRow={clientType === ClientType.ClaudeCode}
            />
          </ViewBox>
        </Section>
      )}

      {/* A tool call's arguments and result, as stored. */}
      {hasToolInput && (
        <Section title="Arguments">
          <ViewBox key={`${eventId}-tool-input`} raw={content.tool_input} name="the tool's arguments" testId="prompt-box-tool-input">
            <ToolValue value={content.tool_input} />
          </ViewBox>
        </Section>
      )}

      {hasToolOutput && (
        <Section title="Result">
          <ViewBox key={`${eventId}-tool-output`} raw={content.tool_output} name="the tool's result" testId="prompt-box-tool-output">
            <ToolValue value={content.tool_output} />
          </ViewBox>
        </Section>
      )}
    </div>
  );
}

/** The types a schema gives a parameter: the one it names, or several set
 *  apart in the schema's order (``["string", "null"]`` reads ``string |
 *  null``). Null for anything else. */
function namedTypes(type: unknown): string | null {
  if (typeof type === "string") return type;
  return Array.isArray(type) && type.length > 0 && isPlainValue(type) ? type.map(valueText).join(" | ") : null;
}

/** A tool parameter's type, as its row shows it: as stored (a JSON Schema
 *  type is a name or a list of names), and ``any`` for a definition that
 *  names none. */
function parameterType(definition: unknown): React.ReactNode {
  if (definition === null) return "null";
  const type = (isPlainObject(definition) ? definition.type : null) ?? "any";
  return namedTypes(type) ?? drawnValue(type);
}

/** The tab's header: the provider's logo (by the model when it names
 *  one), the provider and, when the content names one, the model. */
function ProviderHeader({ provider, model }: { provider: string; model: string }) {
  return (
    <div className="flex items-center gap-2 pb-3" style={{ borderBottom: "1px solid var(--border-subtle)" }}>
      <ProviderLogo provider={getProvider(model) !== "unknown" ? getProvider(model) : (provider as "anthropic" | "openai" | "unknown")} size={16} />
      <span className="text-[13px]" style={{ color: "var(--text-secondary)" }}>{provider}</span>
      {model && (
        <>
          <span style={{ color: "var(--muted-text)" }}>·</span>
          <span data-testid="prompt-viewer-model" className="font-mono text-[13px]" style={{ color: "var(--text-secondary)" }}>{model}</span>
        </>
      )}
    </div>
  );
}

/* ---- Embeddings ----
 *
 * An embeddings call sends inputs and gets vectors back. The sensor
 * stores the request's inputs as sent in ``input``, under the provider
 * that took them, and no response body (``response`` is ``{}``; the
 * vectors are kept apart and the content API does not return them).
 * The view shows the inputs under the provider's own name for them,
 * drawn by the expanded event row's input view, and, under Output, the
 * event's ``output_dimensions``: never a vector, and never the empty
 * response.
 */

/** The section an embeddings call's input is shown under, in the
 *  provider's terms (its title, and what the box's toggle names): a
 *  google-genai ``embed_content`` request sends ``contents``; the OpenAI
 *  and litellm embeddings APIs take ``input``. */
function embeddingsInputSection(provider: string): { title: string; name: string } {
  return provider === GOOGLE_PROVIDER
    ? { title: "Contents", name: "the contents" }
    : { title: "Input", name: "the input" };
}

/** The label of the box that shows an embeddings event's
 *  ``output_dimensions``: the stored field's name. */
const OUTPUT_DIMENSIONS_FIELD = "output_dimensions";

/** The title of the section that box is in. Its ``output_dimensions``
 *  (how many vectors the call returned, and the dimension of each) is
 *  the event's metadata, not a stored response: the sensor stores no
 *  response for an embeddings call, and the content API does not
 *  return the vectors. */
const EMBEDDINGS_OUTPUT_SECTION_TITLE = "Output";

function EmbeddingsContent({
  content,
  eventId,
  outputDimensions,
}: {
  content: EventContent;
  eventId: string;
  outputDimensions?: OutputDimensions | null;
}) {
  const provider = storedText(content.provider, "unknown");
  const model = valueText(content.model ?? "");
  const section = embeddingsInputSection(provider);
  const dimensions = isPlainObject(outputDimensions) ? outputDimensions : null;
  return (
    <div data-testid="prompt-viewer-embeddings" className="flex flex-col px-3 py-2">
      <ProviderHeader provider={provider} model={model} />

      <Section title={section.title}>
        {/* The content API leaves out an input stored as null; the JSON
            view shows what is stored, null. */}
        <ViewBox key={`${eventId}-embeddings-input`} raw={content.input ?? null} name={section.name} testId="prompt-box-embeddings-input">
          <EmbeddingsInput input={content.input} />
        </ViewBox>
      </Section>

      {dimensions && (
        <Section title={EMBEDDINGS_OUTPUT_SECTION_TITLE}>
          <ViewBox
            key={`${eventId}-embeddings-output`}
            raw={dimensions}
            name={`the event's ${OUTPUT_DIMENSIONS_FIELD}`}
            testId="prompt-box-embeddings-output"
            label={<BlockLabel>{OUTPUT_DIMENSIONS_FIELD}</BlockLabel>}
          >
            <div data-testid="embeddings-output-dimensions" className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)" }}>
              <KeyValueList data={dimensions} />
            </div>
          </ViewBox>
        </Section>
      )}
    </div>
  );
}

/** True when a stored value holds something to show: not null, and not
 *  an empty string, list or object. */
function hasStoredValue(value: unknown): boolean {
  if (value == null) return false;
  if (typeof value === "string") return value.length > 0;
  if (Array.isArray(value)) return value.length > 0;
  if (isPlainObject(value)) return Object.keys(value).length > 0;
  return true;
}

/** A tool's arguments or result as stored: an object as labelled
 *  fields, text as written (pretty-printed when it holds JSON), any
 *  other value as JSON. */
function ToolValue({ value }: { value: unknown }) {
  if (!hasStoredValue(value)) {
    return <div className="text-xs" style={{ color: "var(--muted-text)" }}>(empty)</div>;
  }
  if (typeof value === "string") return <TextOrJson text={value} />;
  if (isPlainObject(value)) {
    return (
      <div data-testid="tool-value-fields" className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)" }}>
        <KeyValueList data={value} />
      </div>
    );
  }
  return <JsonBox data={value} />;
}

/* ---- OpenAI Responses request ----
 *
 * The Responses API takes ``instructions`` (top-level system text) and
 * ``input``: a string, or a list of input items (messages with content
 * parts, ``function_call`` and ``function_call_output`` items,
 * ``reasoning`` items and the hosted tools' own items). The sensor
 * stores both verbatim, so they render here in the API's own terms,
 * never rewritten into a chat ``messages`` list (CLAUDE.md rule 20). An
 * item type this renderer does not know shows labelled by its ``type``
 * with its JSON. A legacy completion's ``prompt``, also stored in
 * ``input``, renders under its own name the same way.
 */

/** The ``object`` the Responses API sets on every response object. */
export const RESPONSES_OBJECT = "response";

/** Whether the content is an OpenAI Responses call: its stored response
 *  is the API's response object. Neither the event nor the content
 *  names the API a call used, and the content's shape alone (no
 *  ``messages``, an ``input``) is also an embeddings call's and a
 *  litellm ``text_completion``'s. */
export function isResponsesContent(content: EventContent): boolean {
  return isPlainObject(content.response) && content.response.object === RESPONSES_OBJECT;
}

/** The ``object`` a legacy completion response carries:
 *  ``text_completion`` (litellm's ``TextCompletionResponse``, the type of
 *  OpenAI's ``completions`` API), or the ``completion`` OpenAI's own API
 *  answers for some models. */
export const TEXT_COMPLETION_OBJECTS: readonly unknown[] = ["text_completion", "completion"];

/** Whether the content is a legacy completion call, whose ``input``
 *  holds the request's ``prompt``: its stored response is a completion
 *  object (see TEXT_COMPLETION_OBJECTS). */
export function isTextCompletionContent(content: EventContent): boolean {
  return isPlainObject(content.response) && TEXT_COMPLETION_OBJECTS.includes(content.response.object);
}

/** A stored request value as sent: text as written (pretty-printed
 *  when it holds JSON), ``(empty)`` for an empty string, anything else
 *  as its JSON. */
function StoredValue({ value }: { value: unknown }) {
  if (typeof value !== "string") return <JsonBox data={value} />;
  return value.length > 0 ? <TextOrJson text={value} /> : <Muted>(empty)</Muted>;
}

/** A call's messages or tools stored as something other than a list: one
 *  box in the list's place, with the value as sent. A list is the caller's
 *  to draw, and a value that holds nothing shows nothing, as an empty list
 *  does. */
function NotAList({
  value,
  title,
  eventId,
  defaultOpen,
}: {
  value: unknown;
  title: "Messages" | "Tools";
  eventId: string;
  defaultOpen?: boolean;
}) {
  if (Array.isArray(value) || !hasStoredValue(value)) return null;
  const field = title.toLowerCase();
  return (
    <Section title={title} defaultOpen={defaultOpen}>
      <ViewBox key={`${eventId}-${field}`} raw={value} name={`the ${field}`} testId={`prompt-box-${field}`}>
        <StoredValue value={value} />
      </ViewBox>
    </Section>
  );
}

/** A legacy completion's ``prompt`` as sent: a string, a list of
 *  prompts (one box each), or token ids (as their JSON). */
function CompletionPrompt({ prompt, eventId }: { prompt: unknown; eventId: string }) {
  if (Array.isArray(prompt) && prompt.length > 0 && prompt.every((p) => typeof p === "string")) {
    return (
      <Section title="Prompt" count={prompt.length}>
        <div className="space-y-2">
          <Entries key={`${eventId}-prompts`} of={prompt} noun="prompts">
            {(text, i) => (
              <ViewBox key={`${eventId}-prompt-${i}`} raw={text} name={`prompt ${i + 1}`} testId={`prompt-box-prompt-${i}`}>
                <StoredValue value={text} />
              </ViewBox>
            )}
          </Entries>
        </div>
      </Section>
    );
  }
  return (
    <Section title="Prompt">
      <ViewBox key={`${eventId}-prompt`} raw={prompt} name="the prompt" testId="prompt-box-prompt">
        <StoredValue value={prompt} />
      </ViewBox>
    </Section>
  );
}

/** The call each ``function_call_output`` item answers, by the item's
 *  index: its ``call_id`` looked up among the ``function_call`` items
 *  before it (the nearest one when a ``call_id`` repeats). An output
 *  whose call is not earlier in the input has no entry. */
export function responsesToolReplies(input: unknown): Map<number, ToolReplyTarget> {
  const replies = new Map<number, ToolReplyTarget>();
  if (!Array.isArray(input)) return replies;
  const callNames = new Map<string, string>();
  input.forEach((item, i) => {
    if (!isPlainObject(item) || typeof item.call_id !== "string" || !item.call_id) return;
    if (item.type === "function_call") {
      const name = callName(item.name);
      if (name) callNames.set(item.call_id, name);
      else callNames.delete(item.call_id);
    } else if (item.type === "function_call_output") {
      const name = callNames.get(item.call_id);
      if (name) replies.set(i, { name, callId: item.call_id });
    }
  });
  return replies;
}

function ResponsesInput({ input, eventId }: { input: unknown; eventId: string }) {
  // The call each output answers, found once per input list.
  const replies = useMemo(() => responsesToolReplies(input), [input]);
  if (!Array.isArray(input)) {
    return (
      <Section title="Input">
        <ViewBox key={`${eventId}-input`} raw={input} name="the input" testId="prompt-box-input">
          <StoredValue value={input} />
        </ViewBox>
      </Section>
    );
  }
  return (
    <Section title="Input" count={input.length}>
      {input.length === 0 ? (
        <Muted>(empty)</Muted>
      ) : (
        <div className="space-y-2">
          <Entries key={`${eventId}-input`} of={input} noun="input items">
            {(item, i) => <ResponsesInputItem key={`${eventId}-input-${i}`} item={item} index={i} reply={replies.get(i)} />}
          </Entries>
        </div>
      )}
    </Section>
  );
}

/** One input item in its own box, labelled by its role (a message) or
 *  its ``type`` (every other item). */
function ResponsesInputItem({ item, index, reply }: { item: unknown; index: number; reply?: ToolReplyTarget }) {
  const obj = isPlainObject(item) ? item : null;
  const type = obj && typeof obj.type === "string" && obj.type ? obj.type : null;
  const role = obj && typeof obj.role === "string" && obj.role ? obj.role : null;
  // A message item's ``type`` is optional: ``{role, content}`` is one.
  const isMessage = role !== null && (type === null || type === "message");
  const kind = isMessage ? "message" : (type ?? (obj ? "item" : "value"));
  const badge = isMessage ? role : kind;

  let body: React.ReactNode;
  if (!obj) {
    body = typeof item === "string" ? <TextOrJson text={item} /> : <JsonBox data={item} />;
  } else if (isMessage) {
    body = <ResponsesMessageContent content={obj.content} />;
  } else if (type === "function_call") {
    body = <ResponsesFunctionCall item={obj} />;
  } else if (type === "function_call_output") {
    body = <ResponsesFunctionCallOutput item={obj} reply={reply} />;
  } else if (type === "reasoning") {
    // The same view a response's reasoning item has: a reasoning item
    // passed back carries the same encrypted content.
    body = <ResponsesReasoningItem item={obj} labelled={false} />;
  } else {
    body = <JsonBox data={obj} />;
  }

  return (
    <div data-testid={`responses-input-item-${index}`} data-item-type={kind}>
      <ViewBox
        raw={item}
        name={`input item ${index + 1} (${badge})`}
        testId={`prompt-box-input-${index}`}
        label={<RoleBadge role={badge} />}
      >
        {body}
      </ViewBox>
    </div>
  );
}

/** A message item's content: a string, or a list of content parts. */
function ResponsesMessageContent({ content }: { content: unknown }) {
  if (typeof content === "string") {
    return <StoredValue value={content} />;
  }
  if (Array.isArray(content)) {
    if (content.length === 0) return <Muted>(empty)</Muted>;
    return (
      <div className="space-y-2">
        <Entries of={content} noun="parts">
          {(part, i) => <ResponsesContentPart key={i} part={part} />}
        </Entries>
      </div>
    );
  }
  if (content == null) return <Muted>(empty)</Muted>;
  return <JsonBox data={content} />;
}

/** What an image, file or audio part points at, without inlining a
 *  data URL's bytes. */
function partReference(value: unknown): string | null {
  if (typeof value !== "string" || value.length === 0) return null;
  return value.startsWith("data:") ? "data URL" : value;
}

/** One content part of a message item, in the Responses API's terms. */
function ResponsesContentPart({ part }: { part: unknown }) {
  if (typeof part === "string") return <TextOrJson text={part} />;
  if (!isPlainObject(part)) return <JsonBox data={part} />;
  const type = typeof part.type === "string" ? part.type : "";
  if ((type === "input_text" || type === "output_text") && typeof part.text === "string") {
    return <TextOrJson text={part.text} />;
  }
  if (type === "refusal" && typeof part.refusal === "string") {
    return <RefusalBlock text={part.refusal} testId="responses-part-refusal" />;
  }
  if (type === "input_image" || type === "input_file" || type === "input_audio") {
    const audio = isPlainObject(part.input_audio) ? part.input_audio : null;
    const detail = [
      part.filename,
      part.detail,
      audio?.format,
      partReference(part.image_url),
      partReference(part.file_url),
      part.file_id,
    ]
      .filter((v): v is string => typeof v === "string" && v.length > 0)
      .join(" · ");
    return (
      // A signed URL is one unbroken token: let it wrap anywhere so it
      // stays inside the box.
      <div
        data-testid="responses-part-media"
        className="text-xs"
        style={{ color: "var(--muted-text)", overflowWrap: "anywhere" }}
      >
        [{type}
        {detail ? ` · ${detail}` : ""}]
      </div>
    );
  }
  return <JsonBox data={part} />;
}

/** A call the model made: the function's name, its ``call_id`` and its
 *  arguments (a JSON string, shown as fields when it parses). */
function ResponsesFunctionCall({ item }: { item: Record<string, unknown> }) {
  const args = item.arguments;
  const parsed = typeof args === "string" ? (parseJsonContainer(args) ?? args) : args;
  return (
    <div
      data-testid="responses-function-call"
      className="rounded-md p-2.5"
      style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}
    >
      <div className="flex items-baseline gap-2">
        <span className="font-mono text-[13px] font-semibold" style={{ color: "var(--event-tool-text)" }}>
          {callName(item.name) ?? "function"}
        </span>
        <CallId value={item.call_id} />
      </div>
      <div className="mt-2">
        {isPlainObject(parsed) && Object.keys(parsed).length > 0 ? (
          <KeyValueList data={parsed} />
        ) : parsed == null || parsed === "" || (isPlainObject(parsed) && Object.keys(parsed).length === 0) ? (
          <Muted>(no arguments)</Muted>
        ) : (
          <BlockValue value={parsed} />
        )}
      </div>
    </div>
  );
}

/** The result handed back for a call: labelled ``tool result`` and,
 *  when the call is earlier in the input, the function's name; then its
 *  ``call_id`` and its output (a string, or a list of content parts). */
function ResponsesFunctionCallOutput({ item, reply }: { item: Record<string, unknown>; reply?: ToolReplyTarget }) {
  const output = item.output;
  return (
    <div data-testid="responses-function-call-output" className="space-y-1">
      <BlockLabel>
        tool result
        {/* The call_id shows whole under the label, so an output whose
            call is not in the input adds nothing to it. */}
        {reply && <ReplyTarget target={reply} />}
      </BlockLabel>
      <CallId value={item.call_id} />
      {typeof output === "string" ? (
        <StoredValue value={output} />
      ) : Array.isArray(output) ? (
        <ResponsesMessageContent content={output} />
      ) : output == null ? (
        <Muted>(no output)</Muted>
      ) : (
        <JsonBox data={output} />
      )}
    </div>
  );
}

/** A reasoning item's summary text. */
function ResponsesReasoning({ summary }: { summary: unknown[] }) {
  return (
    <div data-testid="responses-reasoning" className="space-y-2">
      {summary.map((entry, i) =>
        isPlainObject(entry) && typeof entry.text === "string" ? (
          <div key={i} className="rounded-md p-2.5" style={{ ...textBoxStyle, color: "var(--text-secondary)" }}>
            {entry.text}
          </div>
        ) : (
          <JsonBox key={i} data={entry} />
        ),
      )}
    </div>
  );
}

function CallId({ value }: { value: unknown }) {
  if (typeof value !== "string" || !value) return null;
  return (
    <span data-testid="responses-call-id" className="truncate font-mono text-[10px]" style={{ color: "var(--muted-text)" }} title={value}>
      {value}
    </span>
  );
}

/* ---- OpenAI Responses response ----
 *
 * A Responses call's stored response is the API's response object (the
 * sensor's ``model_dump``; for a streamed call the response its
 * terminal ``response.completed`` / ``.incomplete`` / ``.failed`` event
 * carried, or the snapshot of a stream left early). Its ``output`` is a
 * list of output items, shown one by one in the API's terms with the
 * request side's components: a ``message`` item's content parts, a
 * ``function_call`` as an input ``function_call`` item shows, a
 * ``reasoning`` item's summary, the hosted tools' calls in a box labelled
 * by their ``type`` with the fields that say what they did, and any
 * other item as its JSON, never dropped. Then the response's ``status``
 * when it is not ``completed`` (with ``incomplete_details``' reason) and
 * its ``error``. The rest of the object (its settings, ``billing``,
 * ``usage`` beyond the token line, the text's ``annotations``) is in the JSON view.
 */

/** The ``status`` of a response that finished normally: shown only
 *  when a response ended otherwise. */
const RESPONSES_STATUS_COMPLETED = "completed";

/** What a response with no output items says (a stream left before its
 *  first item, a failed call). */
const NO_OUTPUT = "(no output)";

/** What a reasoning item with no summary (and no reasoning text) says:
 *  the model reasoned, and returned no summary of it. */
const NO_SUMMARY = "(no summary)";

/** What a hosted tool's call with none of its fields stored says. */
const NO_DETAILS = "(no details)";

/** The mark under a reasoning item whose ``encrypted_content`` the
 *  response carries (a caller that asked for it to pass reasoning back
 *  without storing it at OpenAI): the field and where it is. The Rendered view
 *  never prints it. */
const ENCRYPTED_REASONING_MARK = "encrypted_content · encrypted reasoning, in JSON";

/** The fields that say what each hosted tool's call did, in the order
 *  they show; every other field (its ``id``, ``type`` and ``status``,
 *  which the label carries) is in the JSON view. An ``action`` object's own fields
 *  show in its place. */
const RESPONSES_TOOL_ITEM_FIELDS: Record<string, readonly string[]> = {
  web_search_call: ["action"],
  file_search_call: ["queries", "results"],
  code_interpreter_call: ["container_id", "code", "outputs"],
  computer_call: ["call_id", "action", "pending_safety_checks"],
  local_shell_call: ["call_id", "action"],
  image_generation_call: ["revised_prompt", "size", "quality", "background", "output_format"],
  mcp_call: ["server_label", "name", "arguments", "output", "error"],
  mcp_list_tools: ["server_label", "tools", "error"],
  mcp_approval_request: ["server_label", "name", "arguments"],
  custom_tool_call: ["name", "call_id", "input"],
};

/** The item type whose ``result`` is the generated image's base64 bytes,
 *  shown as a placeholder with its size, never the bytes. */
const IMAGE_GENERATION_CALL = "image_generation_call";

/** An ``action``'s fields as its call shows them: its ``type`` first,
 *  then the rest as stored, skipping the ones not stored and a web
 *  search's ``queries`` when it only repeats its ``query``. */
function actionFields(action: Record<string, unknown>): Array<[string, unknown]> {
  const entries = Object.entries(action).filter(([, value]) => value != null);
  const repeatsQuery =
    Array.isArray(action.queries) && action.queries.length === 1 && action.queries[0] === action.query;
  return [
    ...entries.filter(([key]) => key === "type"),
    ...entries.filter(([key]) => key !== "type" && !(key === "queries" && repeatsQuery)),
  ];
}

/** A code interpreter output as its call shows it: an ``image``
 *  output's ``url`` by the request side's rule for a part's reference (a
 *  data URL is named, never printed), any other output (its ``logs``) as
 *  stored. */
function codeInterpreterOutput(output: unknown): unknown {
  if (!isPlainObject(output) || output.type !== "image" || typeof output.url !== "string") return output;
  return { ...output, url: partReference(output.url) };
}

/** The fields a hosted tool's call shows, by its ``type``: those its
 *  type lists (an ``action``'s own fields in its place, ``arguments``
 *  parsed as a function call's are, an MCP tool list as its tools'
 *  names, a code interpreter's image outputs by reference), skipping the
 *  ones not stored. */
function responsesToolFields(type: string, item: Record<string, unknown>): Record<string, unknown> {
  const fields: Record<string, unknown> = {};
  for (const name of entryFor(RESPONSES_TOOL_ITEM_FIELDS, type) ?? []) {
    const value = item[name];
    if (value == null) continue;
    if (name === "action" && isPlainObject(value)) {
      for (const [key, inner] of actionFields(value)) fields[key] = inner;
    } else if (name === "arguments") {
      fields[name] = functionArguments(value);
    } else if (name === "outputs" && Array.isArray(value)) {
      fields[name] = value.map(codeInterpreterOutput);
    } else if (name === "tools" && Array.isArray(value)) {
      fields[name] = value.map((tool) => (isPlainObject(tool) && typeof tool.name === "string" ? tool.name : tool));
    } else {
      fields[name] = value;
    }
  }
  return fields;
}

function ResponsesOutput({ response, output }: { response: Record<string, unknown>; output: unknown[] }) {
  return (
    <div data-testid="responses-output" className="space-y-2">
      {output.length === 0 ? (
        <Muted testId="responses-no-output">{NO_OUTPUT}</Muted>
      ) : (
        <Entries of={output} noun="output items">
          {(item, i) => <ResponsesOutputItem key={i} item={item} index={i} />}
        </Entries>
      )}
      <ResponsesStatus response={response} />
    </div>
  );
}

/** One output item, in the Responses API's terms. */
function ResponsesOutputItem({ item, index }: { item: unknown; index: number }) {
  const obj = isPlainObject(item) ? item : null;
  const type = obj && typeof obj.type === "string" && obj.type ? obj.type : null;
  let body: React.ReactNode;
  if (!obj) {
    body = <JsonBox data={item} />;
  } else if (type === "message") {
    body = <ResponsesMessageContent content={obj.content} />;
  } else if (type === "function_call") {
    body = <ResponsesFunctionCall item={obj} />;
  } else if (type === "reasoning") {
    body = <ResponsesReasoningItem item={obj} />;
  } else if (type !== null && entryFor(RESPONSES_TOOL_ITEM_FIELDS, type)) {
    body = <ResponsesToolItem type={type} item={obj} />;
  } else {
    body = (
      <div>
        <BlockLabel>{type ?? "item"}</BlockLabel>
        <JsonBox data={obj} />
      </div>
    );
  }
  return (
    <div data-testid={`responses-output-item-${index}`} data-item-type={type ?? "value"}>
      {body}
    </div>
  );
}

/** A reasoning item, in a response's output or passed back in a
 *  request's input: its summary text (else its reasoning text, else
 *  NO_SUMMARY), and the mark for its encrypted content when it carries
 *  one; the encrypted content is never printed in the Rendered view.
 *  ``labelled`` puts ``reasoning`` over it, as a response's items are
 *  labelled; an input item's box already carries its type's badge. */
function ResponsesReasoningItem({ item, labelled = true }: { item: Record<string, unknown>; labelled?: boolean }) {
  const summary = Array.isArray(item.summary) ? item.summary : [];
  const text = Array.isArray(item.content) ? item.content : [];
  const shown = summary.length > 0 ? summary : text;
  const encrypted = typeof item.encrypted_content === "string" && item.encrypted_content.length > 0;
  return (
    <div data-testid="responses-reasoning-item">
      {labelled && <BlockLabel>reasoning</BlockLabel>}
      {shown.length > 0 ? <ResponsesReasoning summary={shown} /> : <Muted>{NO_SUMMARY}</Muted>}
      {encrypted && <JsonOnlyMark testId="responses-encrypted-reasoning" text={ENCRYPTED_REASONING_MARK} />}
    </div>
  );
}

/** A hosted tool's call: labelled by its ``type`` (and its ``status``
 *  when it did not complete), then the fields that say what it did, in
 *  the box a call shows in; an image generation's result as a
 *  placeholder naming its format and size, and saying so when the
 *  sensor cut the bytes to fit the event size limit (as a Gemini inline
 *  payload's placeholder does). */
function ResponsesToolItem({ type, item }: { type: string; item: Record<string, unknown> }) {
  const fields = responsesToolFields(type, item);
  const status = typeof item.status === "string" && item.status !== RESPONSES_STATUS_COMPLETED ? item.status : null;
  const image = type === IMAGE_GENERATION_CALL && typeof item.result === "string" && item.result.length > 0 ? item.result : null;
  const format = typeof item.output_format === "string" && item.output_format ? item.output_format : null;
  const size = image !== null ? inlineDataSize(image) : null;
  return (
    <div data-testid="responses-tool-item">
      <BlockLabel>
        {type}
        {status ? ` · ${status}` : ""}
      </BlockLabel>
      <div className="space-y-2 rounded-md p-2.5" style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}>
        {Object.keys(fields).length > 0 ? <KeyValueList data={fields} /> : image === null && <Muted>{NO_DETAILS}</Muted>}
        {size !== null && (
          <BytesPlaceholder testId="responses-image-result">
            [image{format ? `/${format}` : ""} · {formatBytes(size.bytes)}
            {size.cut ? ` · ${CUT_TO_FIT}` : ""}]
          </BytesPlaceholder>
        )}
      </div>
    </div>
  );
}

/** The response's own outcome, under its items: its ``status`` when it
 *  is not ``completed``, with ``incomplete_details``' reason, and its
 *  ``error``'s code and message. */
function ResponsesStatus({ response }: { response: Record<string, unknown> }) {
  const status = typeof response.status === "string" ? response.status : null;
  const details = isPlainObject(response.incomplete_details) ? response.incomplete_details : null;
  const reason = details && typeof details.reason === "string" && details.reason ? details.reason : null;
  const error = isPlainObject(response.error) ? response.error : null;
  const errorText = error
    ? [error.code, error.message].filter((v): v is string => typeof v === "string" && v.length > 0).join(" · ") ||
      compactJson(error)
    : null;
  const showStatus = (status !== null && status !== RESPONSES_STATUS_COMPLETED) || reason !== null;
  if (!showStatus && errorText === null) return null;
  return (
    <>
      {showStatus && (
        <DetailNote testId="responses-status">
          {status !== null ? `status · ${status}` : "incomplete_details"}
          {reason ? ` · ${reason}` : ""}
        </DetailNote>
      )}
      {errorText !== null && <DetailNote testId="responses-error">error · {errorText}</DetailNote>}
    </>
  );
}

/* ---- OpenTelemetry GenAI content ----
 *
 * An agent framework that reports over OpenTelemetry (Pydantic AI,
 * Strands Agents, OpenAI Agents, Google ADK) sends its messages in
 * shapes of its own: the GenAI conventions' ``{role, parts}`` messages,
 * Strands' Bedrock-style ``{role, content: [{text} | {toolUse} |
 * {toolResult}]}`` under the older conventions, text that is a Python
 * repr of an SDK object. None of them is a provider's wire format, so
 * ingestion stores them as sent under ``provider=otel_genai`` and they
 * render here in their own terms, never converted into the Anthropic
 * or OpenAI shape the branches above read (CLAUDE.md rule 20). A part
 * or block this renderer does not know shows as its JSON, and content
 * with no messages, response or tool input and output shows as stored.
 */

/** The ``event_content.provider`` of OpenTelemetry GenAI content. */
export const OTEL_GENAI_PROVIDER = "otel_genai";

/** The header's name for where OpenTelemetry GenAI content comes from. */
export const OTEL_GENAI_SOURCE_LABEL = "OpenTelemetry GenAI";

/** The content's stored fields that identify it rather than hold it,
 *  left out of the generic view. */
const OTEL_GENAI_ID_FIELDS = new Set(["event_id", "session_id", "provider", "model", "captured_at"]);

/** A stored value as a list of messages: a list as it is, any other
 *  value that holds something as a list of one, and an empty list for
 *  nothing (``[]``, ``{}``, null), which ingestion stores for a call
 *  without a response and for every tool call. */
function genaiList(value: unknown): unknown[] {
  if (Array.isArray(value)) return value;
  if (isPlainObject(value)) return Object.keys(value).length > 0 ? [value] : [];
  if (typeof value === "string") return value.trim() ? [value] : [];
  return value == null ? [] : [value];
}

/** The system instructions: the list of parts the framework sent, as
 *  stored; text that holds a JSON list or object (how such content is
 *  also stored) is that JSON, and any other text is the instructions as
 *  sent. */
function genaiSystem(systemPrompt: unknown): unknown {
  if (Array.isArray(systemPrompt)) return systemPrompt.length > 0 ? systemPrompt : undefined;
  if (systemPrompt == null || systemPrompt === "") return undefined;
  return typeof systemPrompt === "string" ? (parseJsonContainer(systemPrompt) ?? systemPrompt) : systemPrompt;
}

function Muted({ children, testId }: { children: React.ReactNode; testId?: string }) {
  return (
    <div data-testid={testId} className="text-xs" style={{ color: "var(--muted-text)" }}>
      {children}
    </div>
  );
}

/** A value as the framework sent it: text (pretty-printed when it holds
 *  JSON), an object as labelled fields, a list as message parts.
 *  ``depth`` counts the tool results the value is in. */
function GenaiValue({ value, depth = 0 }: { value: unknown; depth?: number }) {
  if (value == null) return <Muted>(none)</Muted>;
  if (typeof value === "string") {
    if (value.length === 0) return <Muted>(empty)</Muted>;
    const parsed = parseJsonContainer(value);
    if (parsed !== undefined) return <GenaiValue value={parsed} depth={depth} />;
    return (
      <div className="rounded-md p-2.5" style={textBoxStyle}>
        {value}
      </div>
    );
  }
  if (Array.isArray(value)) return <GenaiParts parts={value} depth={depth} />;
  if (isPlainObject(value)) {
    if (Object.keys(value).length === 0) return <Muted>(empty)</Muted>;
    return (
      <div className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)" }}>
        <KeyValueList data={value} />
      </div>
    );
  }
  return (
    <div className="rounded-md p-2.5" style={textBoxStyle}>
      {String(value)}
    </div>
  );
}

/** A tool call inside a message: the tool's name and its arguments. */
function GenaiToolCall({ name, args, id }: { name: unknown; args: unknown; id: unknown }) {
  const parsed = typeof args === "string" ? (parseJsonContainer(args) ?? args) : args;
  return (
    <div
      data-testid="genai-part-tool-call"
      className="rounded-md p-2.5"
      style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}
    >
      <div className="flex items-baseline gap-2">
        <span className="font-mono text-[13px] font-semibold" style={{ color: "var(--event-tool-text)" }}>
          {callName(name) ?? UNNAMED_TOOL}
        </span>
        {typeof id === "string" && id && (
          <span className="truncate font-mono text-[10px]" style={{ color: "var(--muted-text)" }} title={id}>
            {id}
          </span>
        )}
      </div>
      <div className="mt-2">
        {isPlainObject(parsed) && Object.keys(parsed).length > 0 ? (
          <KeyValueList data={parsed} />
        ) : parsed == null || (isPlainObject(parsed) && Object.keys(parsed).length === 0) ? (
          <Muted>(no arguments)</Muted>
        ) : (
          <BlockValue value={parsed} />
        )}
      </div>
    </div>
  );
}

/** A tool's result inside a message, with the call it answers. */
function GenaiToolResponse({
  name,
  value,
  id,
  status,
  depth,
}: {
  name: unknown;
  value: unknown;
  id: unknown;
  status?: unknown;
  depth: number;
}) {
  return (
    <div data-testid="genai-part-tool-response">
      <BlockLabel>
        tool result
        {callName(name) ? ` · ${callName(name)}` : ""}
        {typeof status === "string" && status ? ` · ${status}` : ""}
      </BlockLabel>
      {typeof id === "string" && id && (
        <div className="mb-1 truncate font-mono text-[10px]" style={{ color: "var(--muted-text)" }} title={id}>
          {id}
        </div>
      )}
      <GenaiValue value={value} depth={depth + 1} />
    </div>
  );
}

/** One part of a message, in the framework's terms. */
function GenaiPart({ part, depth }: { part: unknown; depth: number }) {
  if (typeof part === "string") return <TextOrJson text={part} />;
  if (!isPlainObject(part)) return <JsonBox data={part} />;
  const type = typeof part.type === "string" ? part.type : "";
  // The GenAI semantic conventions' message parts.
  if (type === "text" && typeof part.content === "string") {
    return <TextOrJson text={part.content} />;
  }
  if (type === "reasoning" && typeof part.content === "string") {
    return (
      <div data-testid="genai-part-reasoning">
        <BlockLabel>reasoning</BlockLabel>
        <div className="rounded-md p-2.5" style={{ ...textBoxStyle, color: "var(--text-secondary)" }}>
          {part.content}
        </div>
      </div>
    );
  }
  if (type === "tool_call" || type === "server_tool_call") {
    return <GenaiToolCall name={part.name} args={part.arguments} id={part.id} />;
  }
  const drawsResults = depth < MAX_NESTED_RESULTS;
  if ((type === "tool_call_response" || type === "server_tool_call_response") && drawsResults) {
    return <GenaiToolResponse name={part.name} value={part.response ?? part.result} id={part.id} depth={depth} />;
  }
  if (type === "uri" || type === "blob" || type === "file") {
    const detail = [part.mime_type, part.modality, type === "uri" ? part.uri : null]
      .filter((v): v is string => typeof v === "string" && v.length > 0)
      .join(" · ");
    return <Muted>[{type}{detail ? ` · ${detail}` : ""}]</Muted>;
  }
  // Strands' Bedrock-style content blocks (the older GenAI conventions).
  if (!type) {
    if (typeof part.text === "string" && Object.keys(part).length === 1) {
      return <TextOrJson text={part.text} />;
    }
    if (isPlainObject(part.toolUse)) {
      const use = part.toolUse;
      return <GenaiToolCall name={use.name} args={use.input} id={use.toolUseId} />;
    }
    if (isPlainObject(part.toolResult) && drawsResults) {
      const result = part.toolResult;
      return <GenaiToolResponse name={null} value={result.content} id={result.toolUseId} status={result.status} depth={depth} />;
    }
  }
  return <JsonBox data={part} />;
}

function GenaiParts({ parts, depth = 0 }: { parts: unknown[]; depth?: number }) {
  if (parts.length === 0) return <Muted>(empty)</Muted>;
  return (
    <div className="space-y-2">
      <Entries of={parts} noun="parts">
        {(part, i) => <GenaiPart key={i} part={part} depth={depth} />}
      </Entries>
    </div>
  );
}

/** A message's body: its ``parts`` (the GenAI conventions), else its
 *  ``content`` (Strands' older events), else its ``message`` (Strands'
 *  older choice event), else the message as stored. */
function GenaiMessageBody({ entry }: { entry: unknown }) {
  if (!isPlainObject(entry)) return <GenaiValue value={entry} />;
  for (const key of ["parts", "content", "message"] as const) {
    const v = entry[key];
    if (Array.isArray(v)) return <GenaiParts parts={v} />;
    if (typeof v === "string") return <TextOrJson text={v} />;
  }
  const rest = Object.fromEntries(
    Object.entries(entry).filter(([k]) => k !== "role" && k !== "finish_reason"),
  );
  return Object.keys(rest).length > 0 ? <JsonBox data={rest} /> : <Muted>(empty)</Muted>;
}

function GenaiMessageBox({
  entry,
  index,
  kind,
  eventId,
}: {
  entry: unknown;
  index: number;
  kind: "message" | "response";
  eventId: string;
}) {
  const msg = isPlainObject(entry) ? entry : null;
  const role =
    msg && typeof msg.role === "string" && msg.role
      ? msg.role
      : kind === "response"
        ? "assistant"
        : `message_${index}`;
  const finish = msg && typeof msg.finish_reason === "string" ? msg.finish_reason : null;
  return (
    <ViewBox
      key={`${eventId}-${kind}-${index}`}
      raw={entry}
      name={`${kind} ${index + 1} (${role})`}
      testId={`prompt-box-${kind}-${index}`}
      label={
        <span className="flex items-center gap-2">
          <RoleBadge role={role} />
          {finish && (
            <span
              data-testid="genai-finish-reason"
              className="font-mono text-[10px]"
              style={{ color: "var(--muted-text)" }}
              title="Why the model stopped"
            >
              {finish}
            </span>
          )}
        </span>
      }
    >
      <GenaiMessageBody entry={entry} />
    </ViewBox>
  );
}

/** A tool definition the call offered the model. */
function GenaiToolDefinition({ entry, index, eventId }: { entry: unknown; index: number; eventId: string }) {
  const tool = isPlainObject(entry) ? entry : {};
  const fn = isPlainObject(tool.function) ? tool.function : {};
  const name =
    typeof tool.name === "string" ? tool.name : typeof fn.name === "string" ? fn.name : `tool_${index}`;
  const desc =
    typeof tool.description === "string"
      ? tool.description
      : typeof fn.description === "string"
        ? fn.description
        : null;
  const schema = isPlainObject(tool.parameters)
    ? tool.parameters
    : isPlainObject(fn.parameters)
      ? fn.parameters
      : null;
  const props = schema && isPlainObject(schema.properties) ? schema.properties : null;
  return (
    <ViewBox
      key={`${eventId}-tool-${index}`}
      raw={entry}
      name={`tool ${name}`}
      testId={`prompt-box-tool-${index}`}
      label={
        <span className="font-mono text-[13px] font-semibold" style={{ color: "var(--event-tool-text)" }}>
          {name}
        </span>
      }
    >
      <div className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}>
        {desc && <div className="text-xs" style={{ color: "var(--text-secondary)" }}>{desc}</div>}
        {props && Object.keys(props).length > 0 && (
          <>
            <div className="mt-2 text-[10px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--muted-text)" }}>
              Parameters
            </div>
            <div className="mt-1 space-y-0.5">
              {Object.entries(props).map(([propName, propDef]) => (
                <div key={propName} className="flex items-center gap-2 font-mono text-xs">
                  <span className="font-medium" style={{ color: "var(--text)" }}>{propName}</span>
                  <span style={{ color: "var(--muted-text)" }}>·</span>
                  <span style={{ color: "var(--muted-text)" }}>
                    {(isPlainObject(propDef) ? namedTypes(propDef.type) : null) ?? "any"}
                  </span>
                </div>
              ))}
            </div>
          </>
        )}
        {!desc && !(props && Object.keys(props).length > 0) && <Muted>(no parameters)</Muted>}
      </div>
    </ViewBox>
  );
}

function OtelGenaiContent({ content, eventId }: { content: EventContent; eventId: string }) {
  const model = valueText(content.model ?? "");
  const provider = getProvider(model);
  const system = genaiSystem(content.system_prompt);
  const messages = Array.isArray(content.messages) ? content.messages : [];
  const response = genaiList(content.response);
  const tools = Array.isArray(content.tools) ? content.tools : [];
  const hasArgs = hasStoredValue(content.tool_input);
  const hasResult = hasStoredValue(content.tool_output);
  const recognised =
    system !== undefined || messages.length > 0 || response.length > 0 || hasArgs || hasResult;
  // Content with none of the above (tool definitions alone, or a field
  // this renderer does not know) shows every stored field as it is.
  const shownAsStored = !recognised && tools.length === 0;
  const stored = Object.fromEntries(
    Object.entries(content).filter(([k, v]) => !OTEL_GENAI_ID_FIELDS.has(k) && hasStoredValue(v)),
  );

  return (
    <div data-testid="prompt-viewer-otel-genai" className="flex flex-col px-3 py-2">
      <div className="flex items-center gap-2 pb-3" style={{ borderBottom: "1px solid var(--border-subtle)" }}>
        {model && provider !== "unknown" && <ProviderLogo provider={provider} size={16} />}
        <span
          data-testid="prompt-viewer-source"
          className="text-[13px]"
          style={{ color: "var(--text-secondary)" }}
          title="Stored as the framework sent it over OpenTelemetry"
        >
          {OTEL_GENAI_SOURCE_LABEL}
        </span>
        {model && (
          <>
            <span style={{ color: "var(--muted-text)" }}>·</span>
            <span className="font-mono text-[13px]" style={{ color: "var(--text-secondary)" }}>{model}</span>
          </>
        )}
      </div>

      {system !== undefined && (
        <Section title="System">
          <ViewBox key={`${eventId}-system`} raw={system} name="the system instructions" testId="prompt-box-system" label={<RoleBadge role="system" />}>
            <GenaiValue value={system} />
          </ViewBox>
        </Section>
      )}

      {messages.length > 0 && (
        <Section title="Messages" count={messages.length}>
          <div className="space-y-2">
            <Entries key={`${eventId}-messages`} of={messages} noun="messages">
              {(entry, i) => <GenaiMessageBox key={`${eventId}-message-${i}`} entry={entry} index={i} kind="message" eventId={eventId} />}
            </Entries>
          </div>
        </Section>
      )}
      {!shownAsStored && <NotAList value={content.messages} title="Messages" eventId={eventId} />}

      {response.length > 0 && (
        <Section title="Response" count={response.length}>
          <div className="space-y-2">
            <Entries key={`${eventId}-response`} of={response} noun="messages">
              {(entry, i) => <GenaiMessageBox key={`${eventId}-response-${i}`} entry={entry} index={i} kind="response" eventId={eventId} />}
            </Entries>
          </div>
        </Section>
      )}

      {hasArgs && (
        <Section title="Arguments">
          <ViewBox key={`${eventId}-tool-input`} raw={content.tool_input} name="the tool's arguments" testId="prompt-box-tool-input">
            <GenaiValue value={content.tool_input} />
          </ViewBox>
        </Section>
      )}

      {hasResult && (
        <Section title="Result">
          <ViewBox key={`${eventId}-tool-output`} raw={content.tool_output} name="the tool's result" testId="prompt-box-tool-output">
            <GenaiValue value={content.tool_output} />
          </ViewBox>
        </Section>
      )}

      {tools.length > 0 && (
        <Section title="Tools" count={tools.length} defaultOpen={!recognised}>
          <div className="space-y-1.5">
            <Entries key={`${eventId}-tools`} of={tools} noun="tools">
              {(entry, i) => <GenaiToolDefinition key={`${eventId}-tool-${i}`} entry={entry} index={i} eventId={eventId} />}
            </Entries>
          </div>
        </Section>
      )}

      {!shownAsStored && <NotAList value={content.tools} title="Tools" eventId={eventId} defaultOpen={!recognised} />}

      {shownAsStored && (
        <Section title="Content">
          <div data-testid="prompt-viewer-otel-genai-generic" className="space-y-2">
            <Muted>This content carries no messages, response or tool input; it is shown as stored.</Muted>
            {Object.keys(stored).length > 0 ? (
              <ViewBox key={`${eventId}-stored`} raw={stored} name="the stored content" testId="prompt-box-stored">
                <div className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)" }}>
                  <KeyValueList data={stored} />
                </div>
              </ViewBox>
            ) : (
              <Muted>(empty)</Muted>
            )}
          </div>
        </Section>
      )}
    </div>
  );
}

/* ---- Gemini (google-genai) ----
 *
 * A Gemini call's content is the request and response bodies as the
 * provider received and returned them: the sensor reads the request the
 * google-genai SDK built, not the caller's arguments. ``input`` holds the
 * body's ``contents`` (a list of turns, each ``{role, parts}``),
 * ``system_prompt`` its ``systemInstruction``'s parts, ``tools`` its
 * ``tools`` and ``response`` the response body (a stream's chunks
 * assembled). The body's spelling is the REST API's names for most
 * fields and the SDK's own for some, and differs by SDK release and
 * platform: google-genai 2.x sends ``inlineData`` with ``mime_type``
 * inside it and a Python function's declaration with
 * ``parameters_json_schema``; 1.64 sends ``mimeType`` and a
 * ``parameters`` schema, and on Vertex AI ``inline_data`` and
 * ``mime_type``. So every field is read under its camelCase and its
 * snake_case name (see geminiField). Everything renders in Gemini's own
 * terms (``contents``, ``parts``, ``user`` / ``model``, ``functionCall``
 * and its ``args``, ``functionResponse``, ``candidates``,
 * ``finishReason``) and nothing is rewritten into another provider's
 * shape (CLAUDE.md rule 20); each box's JSON view is the stored piece as it
 * is. An embeddings event (its type, which the drawer passes) keeps the
 * view every provider's embeddings have.
 */

/** The provider name the sensor stores on a google-genai call. */
export const GOOGLE_PROVIDER = "google";

/** The event type of an embeddings call, which keeps the view every
 *  provider's embeddings have (see EmbeddingsContent). */
export const EMBEDDINGS_EVENT_TYPE = "embeddings";

/** What a function call with nothing in its ``args`` says: Gemini's
 *  name for the field. */
const NO_ARGS = "(no args)";

/** What a candidate whose ``content`` carries no ``parts`` says. */
const NO_PARTS = "(no parts)";

/** The finish reason of a candidate that ended normally: shown only when
 *  a candidate stopped for another reason. */
const GEMINI_FINISH_STOP = "STOP";

/** The two spellings of a part's thought signature. */
const SIGNATURE_FIELDS = ["thoughtSignature", "thought_signature"] as const;

/** Bytes in a kilobyte and a megabyte, for an inline payload's size. */
const BYTES_PER_KB = 1024;
const BYTES_PER_MB = BYTES_PER_KB * 1024;

/** The end the sensor gives a string it cut to keep an event under its
 *  size limit: ``… [flightdeck: kept N of M bytes to fit the event size
 *  limit]``, M the whole string's size in UTF-8 bytes. Its shape is the
 *  sensor's ``truncation_marker`` (sensor/flightdeck_sensor/transport/
 *  body_limit.py); the two must change together. An inline payload over
 *  the cap (about half a megabyte of base64) is stored cut. */
const SENSOR_CUT_MARKER = /… \[flightdeck: kept (\d+) of (\d+) bytes to fit the event size limit\]$/;

/** What an inline payload the sensor cut says after its size. */
const CUT_TO_FIT = "cut to fit the event size limit";

/** The role badge colours of a Gemini turn, the Prompts tab's own: a
 *  ``user`` turn as any user message, a ``model`` turn as an assistant
 *  message. Kept apart from roleBadgeStyles, which other providers'
 *  views read. */
const geminiRoleBadgeStyles: Record<string, { bg: string; color: string; border: string }> = {
  user: roleChip("var(--event-llm)", "var(--event-llm-text)"),
  model: roleChip("var(--accent)", "var(--accent-text)"),
};

/** Whether the content is a google-genai call's request and response,
 *  which the Gemini view shows: stored under ``provider`` ``google`` by
 *  an event that is not an embeddings call. The event's type decides,
 *  not the content's shape: a generate call whose response was stored
 *  as ``{}`` or not at all is still one. */
export function isGeminiContent(content: EventContent, eventType?: string | null): boolean {
  return content.provider === GOOGLE_PROVIDER && eventType !== EMBEDDINGS_EVENT_TYPE;
}

/** A field of a Gemini body under either of its spellings: the REST
 *  API's camelCase name, else the SDK's snake_case one. */
function geminiField(obj: Record<string, unknown>, camel: string, snake: string): unknown {
  return obj[camel] !== undefined ? obj[camel] : obj[snake];
}

function geminiText(obj: Record<string, unknown>, camel: string, snake: string): string | null {
  const v = geminiField(obj, camel, snake);
  return typeof v === "string" && v.length > 0 ? v : null;
}

function geminiCount(obj: Record<string, unknown>, camel: string, snake: string): number | undefined {
  const v = geminiField(obj, camel, snake);
  return typeof v === "number" ? v : undefined;
}

/** A line of stored detail the reader needs (why a Gemini candidate
 *  stopped, a prompt the filters blocked, a Responses call's status), in
 *  the secondary text colour, which reads at 4.5:1 or better on the
 *  drawer in both themes. */
function DetailNote({ children, testId }: { children: React.ReactNode; testId: string }) {
  return (
    <div
      data-testid={testId}
      className="font-mono text-[12px]"
      style={{ color: "var(--text-secondary)", overflowWrap: "anywhere" }}
    >
      {children}
    </div>
  );
}

/** A part that stands for bytes or a file (a Gemini inline payload or
 *  file, a Responses image generation's result), in the box a call's
 *  part shows in, its text in the primary colour. */
function BytesPlaceholder({ children, testId }: { children: React.ReactNode; testId: string }) {
  return (
    <div
      data-testid={testId}
      className="rounded-md p-2.5 font-mono text-[12px]"
      style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)", color: "var(--text)", overflowWrap: "anywhere" }}
    >
      {children}
    </div>
  );
}

/** The size of base64 text's bytes, read from its length (the bytes are
 *  never decoded): four characters hold three bytes, less the padding. */
function base64Size(text: string): number {
  const padding = text.endsWith("==") ? 2 : text.endsWith("=") ? 1 : 0;
  return Math.max(0, Math.floor((text.length * 3) / 4) - padding);
}

/** An inline payload's size, from its stored base64 text, and whether
 *  the sensor cut that text to fit the event size limit: a cut text ends
 *  in the sensor's marker (see SENSOR_CUT_MARKER), whose total names the
 *  whole text's length, which the size is read from. A marker anywhere
 *  but the end is data. */
export function inlineDataSize(data: string): { bytes: number; cut: boolean } {
  const marker = SENSOR_CUT_MARKER.exec(data);
  if (marker) return { bytes: Math.floor((Number(marker[2]) * 3) / 4), cut: true };
  return { bytes: base64Size(data), cut: false };
}

function formatBytes(bytes: number): string {
  if (bytes < BYTES_PER_KB) return `${bytes} B`;
  if (bytes < BYTES_PER_MB) return `${(bytes / BYTES_PER_KB).toFixed(1)} KB`;
  return `${(bytes / BYTES_PER_MB).toFixed(1)} MB`;
}

/** The thought signature field a part carries, as stored, or null. */
function signatureField(part: unknown): string | null {
  if (!isPlainObject(part)) return null;
  return SIGNATURE_FIELDS.find((field) => part[field] !== undefined) ?? null;
}

/** Whether a signed part holds nothing but its signature: no field
 *  besides it but an empty ``text`` or a ``thought`` flag. */
function isSignatureOnly(part: Record<string, unknown>): boolean {
  return Object.entries(part).every(
    ([key, value]) =>
      (SIGNATURE_FIELDS as readonly string[]).includes(key) || key === "thought" || (key === "text" && value === ""),
  );
}

/** The mark under a turn whose parts carry thought signatures: the field
 *  as stored and that its values, opaque bytes the model reads back, are
 *  in the JSON view. Shown once per turn; the values are never rendered. */
function ThoughtSignatureMark({ field }: { field: string }) {
  return <JsonOnlyMark testId="gemini-thought-signature" text={`${field} · opaque bytes, in JSON`} />;
}

/** The mark under a piece whose stored value the Rendered view does not
 *  show (opaque or encrypted bytes): the field as stored and where its
 *  value is, in the secondary text colour. */
function JsonOnlyMark({ testId, text }: { testId: string; text: string }) {
  return (
    <div data-testid={testId} className="mt-1 flex justify-end">
      <span className="font-mono text-[10px] tracking-[0.04em]" style={{ color: "var(--text-secondary)" }}>
        {text}
      </span>
    </div>
  );
}

/** The name of each function call in a list of turns, by its ``id``,
 *  for a function response that carries an id and no name; a later call
 *  that reuses an id replaces the earlier one. */
export function geminiCallNames(contents: unknown): Map<string, string> {
  const names = new Map<string, string>();
  if (!Array.isArray(contents)) return names;
  for (const entry of contents) {
    if (!isPlainObject(entry) || !Array.isArray(entry.parts)) continue;
    for (const part of entry.parts) {
      if (!isPlainObject(part)) continue;
      const call = geminiField(part, "functionCall", "function_call");
      if (!isPlainObject(call)) continue;
      const id = typeof call.id === "string" && call.id ? call.id : null;
      const name = callName(call.name);
      if (id && name) names.set(id, name);
    }
  }
  return names;
}

/** A function's response, labelled ``function response`` and the
 *  function it answers (its ``name``, else the call its ``id`` names),
 *  the way a tool's reply is labelled ``tool result``. */
function GeminiFunctionResponse({ reply, callNames }: { reply: Record<string, unknown>; callNames: Map<string, string> }) {
  const id = typeof reply.id === "string" && reply.id ? reply.id : null;
  const name = callName(reply.name) ?? (id ? callNames.get(id) ?? null : null);
  return (
    <div data-testid="gemini-function-response">
      <BlockLabel>
        function response
        <ReplyTarget target={{ name, callId: id }} />
      </BlockLabel>
      <ToolValue value={reply.response} />
    </div>
  );
}

/** One part, in Gemini's terms; its thought signature, if any, is the
 *  turn's mark's to show. */
function GeminiPart({ part, callNames }: { part: unknown; callNames: Map<string, string> }) {
  if (typeof part === "string") return <TextOrJson text={part} />;
  if (!isPlainObject(part)) return <JsonBox data={part} />;
  if (typeof part.text === "string") {
    if (part.thought === true) {
      return (
        <div data-testid="gemini-part-thought">
          <BlockLabel>thought</BlockLabel>
          <div className="rounded-md p-2.5" style={{ ...textBoxStyle, color: "var(--text-secondary)" }}>
            {part.text}
          </div>
        </div>
      );
    }
    return <TextOrJson text={part.text} />;
  }
  const call = geminiField(part, "functionCall", "function_call");
  if (isPlainObject(call)) {
    return <ToolUseBox name={callName(call.name) ?? UNNAMED_TOOL} input={call.args} emptyText={NO_ARGS} />;
  }
  const reply = geminiField(part, "functionResponse", "function_response");
  if (isPlainObject(reply)) return <GeminiFunctionResponse reply={reply} callNames={callNames} />;
  const blob = geminiField(part, "inlineData", "inline_data");
  if (isPlainObject(blob)) {
    const mime = geminiText(blob, "mimeType", "mime_type");
    const name = geminiText(blob, "displayName", "display_name");
    const size = typeof blob.data === "string" ? inlineDataSize(blob.data) : null;
    const detail = [mime ?? "inline data", size ? formatBytes(size.bytes) : null, size?.cut ? CUT_TO_FIT : null, name]
      .filter((v): v is string => v !== null)
      .join(" · ");
    return <BytesPlaceholder testId="gemini-part-inline-data">[{detail}]</BytesPlaceholder>;
  }
  const file = geminiField(part, "fileData", "file_data");
  if (isPlainObject(file)) {
    const detail = [geminiText(file, "mimeType", "mime_type"), geminiText(file, "fileUri", "file_uri")]
      .filter((v): v is string => v !== null)
      .join(" · ");
    return <BytesPlaceholder testId="gemini-part-file-data">[file{detail ? ` · ${detail}` : ""}]</BytesPlaceholder>;
  }
  const code = geminiField(part, "executableCode", "executable_code");
  if (isPlainObject(code)) {
    const language = typeof code.language === "string" && code.language ? code.language : null;
    return (
      <div data-testid="gemini-part-executable-code">
        <BlockLabel>executable code{language ? ` · ${language}` : ""}</BlockLabel>
        <BlockValue value={typeof code.code === "string" ? code.code : ""} />
      </div>
    );
  }
  const result = geminiField(part, "codeExecutionResult", "code_execution_result");
  if (isPlainObject(result)) {
    const outcome = typeof result.outcome === "string" && result.outcome ? result.outcome : null;
    return (
      <div data-testid="gemini-part-code-execution-result">
        <BlockLabel>code execution result{outcome ? ` · ${outcome}` : ""}</BlockLabel>
        <BlockValue value={typeof result.output === "string" ? result.output : ""} />
      </div>
    );
  }
  return <JsonBox data={part} />;
}

/** A turn's parts, then, when any carries a thought signature, one mark
 *  for them all. A part that holds nothing but its signature shows
 *  nothing of its own. */
function GeminiParts({ parts, callNames }: { parts: unknown; callNames: Map<string, string> }) {
  if (!Array.isArray(parts)) return <JsonBox data={parts} />;
  if (parts.length === 0) return <Muted>(empty)</Muted>;
  const field = parts.map(signatureField).find((f) => f !== null) ?? null;
  return (
    <div className="space-y-2">
      <Entries of={parts} noun="parts">
        {(part, i) =>
          isPlainObject(part) && signatureField(part) !== null && isSignatureOnly(part) ? null : (
            <GeminiPart key={i} part={part} callNames={callNames} />
          )
        }
      </Entries>
      {field !== null && <ThoughtSignatureMark field={field} />}
    </div>
  );
}

/** A turn of ``contents``: its parts, or the turn as stored when it has
 *  none. */
function GeminiTurn({ entry, callNames }: { entry: unknown; callNames: Map<string, string> }) {
  if (isPlainObject(entry) && Array.isArray(entry.parts)) return <GeminiParts parts={entry.parts} callNames={callNames} />;
  if (typeof entry === "string") return <TextOrJson text={entry} />;
  return <JsonBox data={entry} />;
}

/** One box of the Tools section: a function declaration, by its name,
 *  or a built-in tool, by the key the body names it under. */
interface GeminiToolBox {
  name: string;
  raw: unknown;
  declaration: Record<string, unknown> | null;
  builtIn: unknown;
}

/** The boxes of a body's ``tools``: each ``functionDeclarations`` entry
 *  (its JSON view that declaration), and each other key of a tool, a built-in
 *  tool such as ``googleSearch`` or ``codeExecution`` (its JSON view the tool
 *  entry it is in). A tool that is not an object is one box of its own. */
export function geminiToolBoxes(tools: unknown): GeminiToolBox[] {
  if (!Array.isArray(tools)) return [];
  const boxes: GeminiToolBox[] = [];
  tools.forEach((tool, i) => {
    if (!isPlainObject(tool)) {
      boxes.push({ name: `tool_${i}`, raw: tool, declaration: null, builtIn: tool });
      return;
    }
    for (const [key, value] of Object.entries(tool)) {
      if ((key === "functionDeclarations" || key === "function_declarations") && Array.isArray(value)) {
        value.forEach((declaration, j) => {
          const decl = isPlainObject(declaration) ? declaration : {};
          const name = typeof decl.name === "string" && decl.name ? decl.name : `${key}[${j}]`;
          boxes.push({ name, raw: declaration, declaration: decl, builtIn: null });
        });
      } else {
        boxes.push({ name: key, raw: tool, declaration: null, builtIn: value });
      }
    }
  });
  return boxes;
}

/** A function declaration in the tool declaration style the other
 *  providers' tools show: its description and its parameters, each with
 *  its type as stored (``string``, or the schema's ``STRING``). */
function GeminiDeclaration({ declaration }: { declaration: Record<string, unknown> }) {
  const desc = typeof declaration.description === "string" && declaration.description ? declaration.description : null;
  const schema =
    geminiField(declaration, "parametersJsonSchema", "parameters_json_schema") ?? declaration.parameters;
  const props = isPlainObject(schema) && isPlainObject(schema.properties) ? schema.properties : null;
  const hasProps = props !== null && Object.keys(props).length > 0;
  return (
    <div className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}>
      {desc && <div className="text-xs" style={{ color: "var(--text-secondary)" }}>{desc}</div>}
      {hasProps && (
        <>
          <div className="mt-2 text-[10px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--muted-text)" }}>
            Parameters
          </div>
          <div className="mt-1 space-y-0.5">
            {Object.entries(props).map(([propName, propDef]) => (
              <div key={propName} className="flex items-center gap-2 font-mono text-xs">
                <span className="font-medium" style={{ color: "var(--text)" }}>{propName}</span>
                <span style={{ color: "var(--muted-text)" }}>·</span>
                <span style={{ color: "var(--muted-text)" }}>
                  {(isPlainObject(propDef) ? namedTypes(propDef.type) : null) ?? "any"}
                </span>
              </div>
            ))}
          </div>
        </>
      )}
      {!desc && !hasProps && <Muted>(no parameters)</Muted>}
    </div>
  );
}

function GeminiBuiltInTool({ value }: { value: unknown }) {
  return (
    <div className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}>
      {isPlainObject(value) && Object.keys(value).length > 0 ? <KeyValueList data={value} /> : <Muted>(no settings)</Muted>}
    </div>
  );
}

/** The response's token counts for the token line every provider's
 *  response shows: the ``usageMetadata`` counts the call's
 *  ``tokens_input`` and ``tokens_output`` are made of (the prompt with
 *  the tool-use prompt; the candidates with the thoughts, which Gemini
 *  counts apart and the other providers' output counts include). */
function geminiTokens(response: Record<string, unknown>): { tokensIn: number | undefined; tokensOut: number | undefined } {
  const usage = geminiField(response, "usageMetadata", "usage_metadata");
  if (!isPlainObject(usage)) return { tokensIn: undefined, tokensOut: undefined };
  const prompt = geminiCount(usage, "promptTokenCount", "prompt_token_count");
  const toolUse = geminiCount(usage, "toolUsePromptTokenCount", "tool_use_prompt_token_count");
  const candidates = geminiCount(usage, "candidatesTokenCount", "candidates_token_count");
  const thoughts = geminiCount(usage, "thoughtsTokenCount", "thoughts_token_count");
  return {
    tokensIn: prompt === undefined && toolUse === undefined ? undefined : (prompt ?? 0) + (toolUse ?? 0),
    tokensOut: candidates === undefined && thoughts === undefined ? undefined : (candidates ?? 0) + (thoughts ?? 0),
  };
}

/** A candidate: its parts, and why it stopped when it did not end
 *  normally, with the model's message about it when it gave one. */
function GeminiCandidate({ candidate, index, label, callNames }: { candidate: Record<string, unknown>; index: number; label: boolean; callNames: Map<string, string> }) {
  const content = candidate.content;
  const finish = geminiText(candidate, "finishReason", "finish_reason");
  const message = geminiText(candidate, "finishMessage", "finish_message");
  return (
    <div data-testid="gemini-candidate" className="space-y-2">
      {label && <BlockLabel>candidate {typeof candidate.index === "number" ? candidate.index : index}</BlockLabel>}
      {isPlainObject(content) && Array.isArray(content.parts) ? (
        <GeminiParts parts={content.parts} callNames={callNames} />
      ) : (
        <Muted>{NO_PARTS}</Muted>
      )}
      {finish !== null && finish !== GEMINI_FINISH_STOP && (
        <DetailNote testId="gemini-finish-reason">
          finishReason · {finish}
          {message ? ` · ${message}` : ""}
        </DetailNote>
      )}
    </div>
  );
}

/** The response body: each candidate, a prompt the filters blocked
 *  before any candidate said plainly, and the token line. */
function GeminiResponse({ response, callNames }: { response: unknown; callNames: Map<string, string> }) {
  if (!isPlainObject(response)) return <JsonBox data={response} />;
  const candidates = Array.isArray(response.candidates) ? response.candidates : [];
  const feedback = geminiField(response, "promptFeedback", "prompt_feedback");
  const blocked = isPlainObject(feedback) ? geminiText(feedback, "blockReason", "block_reason") : null;
  const { tokensIn, tokensOut } = geminiTokens(response);
  let body: React.ReactNode;
  if (candidates.length > 0) {
    body = (
      <div className="space-y-3">
        {candidates.map((candidate, i) =>
          isPlainObject(candidate) ? (
            <GeminiCandidate key={i} candidate={candidate} index={i} label={candidates.length > 1} callNames={callNames} />
          ) : (
            <JsonBox key={i} data={candidate} />
          ),
        )}
      </div>
    );
  } else if (blocked !== null) {
    const message = isPlainObject(feedback) ? geminiText(feedback, "blockReasonMessage", "block_reason_message") : null;
    body = (
      <DetailNote testId="gemini-prompt-blocked">
        The prompt was blocked (blockReason {blocked}): the model returned no candidates.
        {message ? ` ${message}` : ""}
      </DetailNote>
    );
  } else {
    body = <JsonBox data={response} />;
  }
  return (
    <div>
      {body}
      <TokenLine tokensIn={tokensIn} tokensOut={tokensOut} />
    </div>
  );
}

/** The header of a google-genai call's view: Google's logo, the provider
 *  and the model (an interaction's agent, when it names one instead). */
function GeminiHeader({ content }: { content: EventContent }) {
  const model = storedText(content.model, "");
  return (
    <div className="flex items-center gap-2 pb-3" style={{ borderBottom: "1px solid var(--border-subtle)" }}>
      <ProviderLogo provider="google" size={16} />
      <span className="text-[13px]" style={{ color: "var(--text-secondary)" }}>{content.provider}</span>
      {model && (
        <>
          <span style={{ color: "var(--muted-text)" }}>·</span>
          <span data-testid="prompt-viewer-model" className="font-mono text-[13px]" style={{ color: "var(--text-secondary)" }}>{model}</span>
        </>
      )}
    </div>
  );
}

/** A google-genai request's tools, one box each, or what it holds in
 *  their place. */
function GeminiTools({ tools, stored, eventId }: { tools: GeminiToolBox[]; stored: unknown; eventId: string }) {
  return (
    <>
      {tools.length > 0 && (
        <Section title="Tools" count={tools.length}>
          <div className="space-y-1.5">
            <Entries key={`${eventId}-tools`} of={tools} noun="tools">
              {(tool, i) => (
                <ViewBox
                  key={`${eventId}-tool-${i}`}
                  raw={tool.raw}
                  name={`tool ${tool.name}`}
                  testId={`prompt-box-tool-${i}`}
                  label={<span className="font-mono text-[13px] font-semibold" style={{ color: "var(--event-tool-text)" }}>{tool.name}</span>}
                >
                  {tool.declaration ? <GeminiDeclaration declaration={tool.declaration} /> : <GeminiBuiltInTool value={tool.builtIn} />}
                </ViewBox>
              )}
            </Entries>
          </div>
        </Section>
      )}
      <NotAList value={stored} title="Tools" eventId={eventId} />
    </>
  );
}

function GeminiContent({ content, eventId }: { content: EventContent; eventId: string }) {
  const turns = Array.isArray(content.input) ? content.input : null;
  // Function calls by id, for a response that names its call by id only.
  const callNames = useMemo(() => geminiCallNames(content.input), [content.input]);
  const tools = useMemo(() => geminiToolBoxes(content.tools), [content.tools]);
  const system = content.system_prompt;
  // A response stored as nothing, or as {} (its dump failed), has no box.
  const response = content.response;
  const hasResponse = response != null && !(isPlainObject(response) && Object.keys(response).length === 0);
  return (
    <div data-testid="prompt-viewer-gemini" className="flex flex-col px-3 py-2">
      <GeminiHeader content={content} />

      {system != null && (
        <Section title="System instruction">
          <ViewBox
            key={`${eventId}-system`}
            raw={system}
            name="the system instruction"
            testId="prompt-box-system"
            label={<RoleBadge role="systemInstruction" label="system instruction" />}
          >
            {typeof system === "string" ? <TextOrJson text={system} /> : <GeminiParts parts={system} callNames={callNames} />}
          </ViewBox>
        </Section>
      )}

      {turns !== null && turns.length > 0 && (
        <Section title="Contents" count={turns.length}>
          <div className="space-y-2">
            <Entries key={`${eventId}-contents`} of={turns} noun="contents">
              {(entry, i) => {
                const role = isPlainObject(entry) && typeof entry.role === "string" && entry.role ? entry.role : null;
                return (
                  <ViewBox
                    key={`${eventId}-content-${i}`}
                    raw={entry}
                    name={`content ${i + 1}${role ? ` (${role})` : ""}`}
                    testId={`prompt-box-content-${i}`}
                    label={role ? <RoleBadge role={role} styles={geminiRoleBadgeStyles} /> : undefined}
                  >
                    <GeminiTurn entry={entry} callNames={callNames} />
                  </ViewBox>
                );
              }}
            </Entries>
          </div>
        </Section>
      )}
      {turns === null && content.input != null && (
        <Section title="Contents">
          <ViewBox key={`${eventId}-contents`} raw={content.input} name="the contents" testId="prompt-box-contents">
            <JsonBox data={content.input} />
          </ViewBox>
        </Section>
      )}

      <GeminiTools tools={tools} stored={content.tools} eventId={eventId} />

      {hasResponse && (
        <Section title="Response">
          <ViewBox key={`${eventId}-response`} raw={response} name="the response" testId="prompt-box-response">
            <GeminiResponse response={response} callNames={callNames} />
          </ViewBox>
        </Section>
      )}
    </div>
  );
}

/* ---- Gemini Interactions ----
 *
 * An Interactions API call (google-genai's ``client.interactions``) is
 * stored under ``google`` too, in shapes that are not ``generateContent``'s.
 * ``input`` is the request's: a text, one content (``{type: "text", text}``),
 * or a list of contents or of steps. ``system_prompt`` is its
 * ``system_instruction``, a text, and ``tools`` its flat tools, each with a
 * ``type``. ``response`` is the interaction: its ``status`` and its
 * ``steps``, what the model and its tools did in order (``thought``,
 * ``model_output``, ``function_call``, ``google_search_call`` and its
 * ``google_search_result``, ...). Every step shows under its ``type``, in
 * the API's own names, and a field or a type the view does not know is
 * shown as stored (CLAUDE.md rule 20).
 */

/** The ``object`` the API sets on an interaction. */
export const INTERACTION_OBJECT = "interaction";

/** The ``status`` of an interaction that ended as asked: shown only when it
 *  is another one (``requires_action``, ``incomplete``, ``failed``, ...). */
const INTERACTION_COMPLETED = "completed";

/** What an interaction without steps says: a stream left before its first,
 *  a background run that had not finished. */
const NO_STEPS = "(no steps)";

/** What a result step that carries no ``result`` says (a file search's). */
const NO_RESULT = "(no result)";

/** The mark under a step that carries a ``signature``, opaque bytes the
 *  model reads back: the Rendered view never prints it. */
const SIGNATURE_MARK = "signature · opaque bytes, in JSON";

/** The ends of the types of a step that is a call and of one that is a
 *  call's result: ``url_context_call`` and ``url_context_result``. */
const CALL_STEP = /_call$/;
const RESULT_STEP = /_result$/;

/** The fields of a step that its box shows in a place of their own or
 *  leaves to the JSON view (ids, a signature). */
const STEP_FIELDS = new Set(["type", "id", "call_id", "name", "arguments", "result", "signature"]);

/** The types of a content that carries media, and of any content, as opposed
 *  to a step. */
const INTERACTION_MEDIA_TYPES: readonly unknown[] = ["image", "audio", "video", "document"];
const INTERACTION_CONTENT_TYPES: readonly unknown[] = ["text", ...INTERACTION_MEDIA_TYPES];

/** The badge colours of an input's boxes: what the user and the model said
 *  as any message of theirs, a call and its result as any tool's. */
const interactionBadgeStyles: Record<string, { bg: string; color: string; border: string }> = {
  user_input: roleChip("var(--event-llm)", "var(--event-llm-text)"),
  model_output: roleChip("var(--accent)", "var(--accent-text)"),
  function_call: roleChip("var(--event-tool)", "var(--event-tool-text)"),
  function_result: roleChip("var(--event-tool)", "var(--event-tool-text)"),
};

/** A content's, a step's or a tool's ``type``, or null. */
function interactionType(value: unknown): string | null {
  return isPlainObject(value) && typeof value.type === "string" && value.type ? value.type : null;
}

/** Whether a Gemini call's content is an interaction's. Its answer says so.
 *  A call that stored none is told by its request: a ``generateContent``
 *  body's contents are a list of turns, which have no ``type``, and its
 *  tools have none either. */
export function isInteractionContent(content: EventContent): boolean {
  const { response } = content;
  if (isPlainObject(response) && Object.keys(response).length > 0) {
    return response.object === INTERACTION_OBJECT || Array.isArray(response.steps);
  }
  const typed = (value: unknown) => (Array.isArray(value) ? value.some((item) => interactionType(item) !== null) : interactionType(value) !== null);
  return typeof content.input === "string" || typed(content.input) || typed(content.tools);
}

/** The name of each call in the lists of steps, by its ``id``, for a result
 *  that carries its ``call_id`` alone. */
function interactionCallNames(...lists: unknown[]): Map<string, string> {
  const names = new Map<string, string>();
  for (const step of lists.flatMap((list) => (Array.isArray(list) ? list : []))) {
    if (!isPlainObject(step) || typeof step.id !== "string") continue;
    const name = callName(step.name);
    if (name) names.set(step.id, name);
  }
  return names;
}

/** One box per tool: a function by its name, with its description and
 *  parameters, and a tool Google or an MCP server hosts by its ``type``,
 *  with its settings. */
function interactionToolBoxes(tools: unknown): GeminiToolBox[] {
  if (!Array.isArray(tools)) return [];
  return tools.map((tool, i) => {
    if (!isPlainObject(tool)) return { name: `tool_${i}`, raw: tool, declaration: null, builtIn: tool };
    const { type, ...settings } = tool;
    if (type === "function") return { name: callName(tool.name) ?? `tool_${i}`, raw: tool, declaration: tool, builtIn: null };
    return { name: typeof type === "string" && type ? type : `tool_${i}`, raw: tool, declaration: null, builtIn: settings };
  });
}

/** One content: text, or a picture, a sound, a video or a document by its
 *  type, its MIME type, its size and where it is, its bytes only in the JSON
 *  view. */
function InteractionContentPiece({ piece }: { piece: unknown }) {
  if (typeof piece === "string") return <TextOrJson text={piece} />;
  if (!isPlainObject(piece)) return <JsonBox data={piece} />;
  if (piece.type === "text" && typeof piece.text === "string") return <TextOrJson text={piece.text} />;
  if (INTERACTION_MEDIA_TYPES.includes(piece.type)) {
    const size = typeof piece.data === "string" ? inlineDataSize(piece.data) : null;
    const detail = [piece.type, piece.mime_type, size && formatBytes(size.bytes), size?.cut && CUT_TO_FIT, partReference(piece.uri)]
      .filter((v): v is string => typeof v === "string" && v.length > 0)
      .join(" · ");
    return <BytesPlaceholder testId="interaction-media">[{detail}]</BytesPlaceholder>;
  }
  return <JsonBox data={piece} />;
}

/** A step's ``content``, or a result given as contents. */
function InteractionContents({ content }: { content: unknown }) {
  if (content == null || (Array.isArray(content) && content.length === 0)) return <Muted>(empty)</Muted>;
  if (!Array.isArray(content)) return <InteractionContentPiece piece={content} />;
  return (
    <div className="space-y-2">
      <Entries of={content} noun="contents">
        {(piece, i) => <InteractionContentPiece key={i} piece={piece} />}
      </Entries>
    </div>
  );
}

/** The fields of a step that no other place of its box shows. A result says
 *  ``is_error`` only when it is one. */
function otherStepFields(step: Record<string, unknown>, shown: readonly string[] = []): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(step).filter(
      ([key, value]) =>
        !STEP_FIELDS.has(key) && !shown.includes(key) && hasStoredValue(value) && !(key === "is_error" && value === false),
    ),
  );
}

/** Such fields under what the step shows, when it has any. */
function OtherStepFields({ fields }: { fields: Record<string, unknown> }) {
  if (Object.keys(fields).length === 0) return null;
  return (
    <div className="rounded-md p-2.5" style={{ background: "var(--bg-elevated)" }}>
      <KeyValueList data={fields} />
    </div>
  );
}

/** What was said: a step's contents, and any other field it carries (a
 *  ``model_output``'s ``error``, the tools a ``system_input`` adds). */
function InteractionMessageStep({ step }: { step: Record<string, unknown> }) {
  const fields = otherStepFields(step, ["content"]);
  return (
    <div className="space-y-2">
      {(hasStoredValue(step.content) || Object.keys(fields).length === 0) && <InteractionContents content={step.content} />}
      <OtherStepFields fields={fields} />
    </div>
  );
}

/** A thought: its summary, set apart from an answer, when the call asked
 *  for one, and any other field it carries. */
function InteractionThought({ step }: { step: Record<string, unknown> }) {
  const summary = Array.isArray(step.summary) ? step.summary : [];
  return (
    <div className="space-y-2">
      {summary.length === 0 && <Muted>{NO_SUMMARY}</Muted>}
      {summary.map((piece, i) =>
        isPlainObject(piece) && typeof piece.text === "string" ? (
          <div key={i} className="rounded-md p-2.5" style={{ ...textBoxStyle, color: "var(--text-secondary)" }}>
            {piece.text}
          </div>
        ) : (
          <InteractionContentPiece key={i} piece={piece} />
        ),
      )}
      <OtherStepFields fields={otherStepFields(step, Array.isArray(step.summary) ? ["summary"] : [])} />
    </div>
  );
}

/** A call the model made, in the box every provider's call shows in: a
 *  function's or an MCP server's tool under its own name, a tool Google
 *  hosts with its arguments alone, since the step's type names it. */
function InteractionCall({ step, type }: { step: Record<string, unknown>; type: string }) {
  const name = callName(step.name);
  const fields = otherStepFields(step);
  return (
    <div className="space-y-2">
      <OtherStepFields fields={fields} />
      {name !== null || type === "function_call" ? (
        <ToolUseBox name={name ?? UNNAMED_TOOL} input={functionArguments(step.arguments)} emptyText={NO_ARGUMENTS} />
      ) : (
        <InteractionArguments value={functionArguments(step.arguments)} />
      )}
    </div>
  );
}

function InteractionArguments({ value }: { value: unknown }) {
  return hasStoredValue(value) ? <ToolValue value={value} /> : <Muted>{NO_ARGUMENTS}</Muted>;
}

/** What a call returned: text, contents, fields, or a hosted tool's list as
 *  its JSON, then the step's other fields (``is_error``). */
function InteractionResult({ step }: { step: Record<string, unknown> }) {
  const { result } = step;
  const contents = Array.isArray(result) && result.length > 0 && result.every((item) => interactionType(item) !== null);
  return (
    <div className="space-y-2">
      {!hasStoredValue(result) ? (
        <Muted>{NO_RESULT}</Muted>
      ) : contents ? (
        <InteractionContents content={result} />
      ) : (
        <ToolValue value={result} />
      )}
      <OtherStepFields fields={otherStepFields(step)} />
    </div>
  );
}

/** The tool a result step answers: its own ``name``, else its call's. */
function resultTarget(step: Record<string, unknown>, callNames: Map<string, string>): string | null {
  if (!RESULT_STEP.test(interactionType(step) ?? "")) return null;
  return callName(step.name) ?? (typeof step.call_id === "string" ? (callNames.get(step.call_id) ?? null) : null);
}

/** What a step says or does, and the mark for its signature. ``label`` is
 *  what stands above it; an input's box has its own. */
function InteractionStep({ step, label }: { step: Record<string, unknown>; label?: React.ReactNode }) {
  const type = interactionType(step) ?? "";
  let body: React.ReactNode;
  if (type === "user_input" || type === "model_output" || type === "system_input") body = <InteractionMessageStep step={step} />;
  else if (type === "thought") body = <InteractionThought step={step} />;
  else if (CALL_STEP.test(type)) body = <InteractionCall step={step} type={type} />;
  else if (RESULT_STEP.test(type)) body = <InteractionResult step={step} />;
  // A type the view does not know, its signature included.
  const known = body !== undefined;
  return (
    <div data-testid="interaction-step" data-step-type={type}>
      {label}
      {known ? body : <JsonBox data={step} />}
      {known && hasStoredValue(step.signature) && <JsonOnlyMark testId="interaction-signature" text={SIGNATURE_MARK} />}
    </div>
  );
}

/** A step of the response, under its type and, for a result, the tool it
 *  answers. */
function InteractionResponseStep({ step, callNames }: { step: Record<string, unknown>; callNames: Map<string, string> }) {
  const target = resultTarget(step, callNames);
  return (
    <InteractionStep
      step={step}
      label={
        <BlockLabel>
          {interactionType(step) ?? "step"}
          {target !== null && <ReplyTarget target={{ name: target, callId: null }} />}
        </BlockLabel>
      }
    />
  );
}

/** One box of the input: a step, or one content of the user's turn. */
function InteractionInputBox({
  item,
  index,
  testId,
  callNames,
}: {
  item: unknown;
  index: number;
  testId: string;
  callNames: Map<string, string>;
}) {
  const type = interactionType(item);
  const step = isPlainObject(item) && !INTERACTION_CONTENT_TYPES.includes(type) ? item : null;
  const target = step ? resultTarget(step, callNames) : null;
  return (
    <ViewBox
      raw={item}
      name={`input ${index + 1}${type ? ` (${type})` : ""}`}
      testId={testId}
      label={
        type && (
          <span className="flex items-baseline gap-2">
            <RoleBadge role={type} styles={interactionBadgeStyles} />
            {target !== null && (
              <span data-testid="tool-reply-target" className="truncate font-mono text-[12px]" style={{ color: "var(--text-secondary)" }}>
                {target}
              </span>
            )}
          </span>
        )
      }
    >
      {step ? <InteractionStep step={step} /> : <InteractionContentPiece piece={item} />}
    </ViewBox>
  );
}

/** The counts the event's ``tokens_input`` and ``tokens_output`` are made
 *  of. Google's total can hold tool-use tokens that no other count names,
 *  and they are input: so the input is the total less the output and the
 *  thoughts, and the named counts where there is no total. */
function interactionTokens(usage: unknown): { tokensIn: number | undefined; tokensOut: number | undefined } {
  if (!isPlainObject(usage)) return { tokensIn: undefined, tokensOut: undefined };
  const count = (field: string) => (typeof usage[field] === "number" ? usage[field] : undefined);
  const input = count("total_input_tokens");
  const toolUse = count("total_tool_use_tokens");
  const output = count("total_output_tokens");
  const thoughts = count("total_thought_tokens");
  const total = count("total_tokens");
  const tokensOut = output === undefined && thoughts === undefined ? undefined : (output ?? 0) + (thoughts ?? 0);
  const named = input === undefined && toolUse === undefined ? undefined : (input ?? 0) + (toolUse ?? 0);
  return { tokensIn: total ? Math.max(total - (tokensOut ?? 0), input ?? 0) : named, tokensOut };
}

/** The interaction: its steps in order, how it ended when that was not
 *  ``completed``, its errors, and the token line. */
function InteractionResponse({ interaction, callNames }: { interaction: Record<string, unknown>; callNames: Map<string, string> }) {
  const steps = Array.isArray(interaction.steps) ? interaction.steps : [];
  const errors = Array.isArray(interaction.errors) ? interaction.errors : [];
  const status = typeof interaction.status === "string" && interaction.status ? interaction.status : null;
  const { tokensIn, tokensOut } = interactionTokens(interaction.usage);
  return (
    <div>
      <div className="space-y-3">
        {steps.length === 0 && <Muted>{NO_STEPS}</Muted>}
        <Entries of={steps} noun="steps">
          {(step, i) =>
            isPlainObject(step) ? (
              <InteractionResponseStep key={i} step={step} callNames={callNames} />
            ) : (
              <JsonBox key={i} data={step} />
            )
          }
        </Entries>
        {status !== null && status !== INTERACTION_COMPLETED && (
          <DetailNote testId="interaction-status">status · {status}</DetailNote>
        )}
        {errors.map((error, i) => (
          <DetailNote key={i} testId="interaction-error">
            error ·{" "}
            {(isPlainObject(error) && [error.code, error.message].filter((v) => hasStoredValue(v)).map(valueText).join(" · ")) ||
              compactJson(error)}
          </DetailNote>
        ))}
      </div>
      <TokenLine tokensIn={tokensIn} tokensOut={tokensOut} />
    </div>
  );
}

function InteractionContent({ content, eventId }: { content: EventContent; eventId: string }) {
  const { input, response, system_prompt: system } = content;
  const interaction = isPlainObject(response) && Object.keys(response).length > 0 ? response : null;
  const callNames = useMemo(() => interactionCallNames(input, interaction?.steps), [input, interaction]);
  const tools = useMemo(() => interactionToolBoxes(content.tools), [content.tools]);
  return (
    <div data-testid="prompt-viewer-interaction" className="flex flex-col px-3 py-2">
      <GeminiHeader content={content} />

      {system != null && (
        <Section title="System instruction">
          <ViewBox
            key={`${eventId}-system`}
            raw={system}
            name="the system instruction"
            testId="prompt-box-system"
            label={<RoleBadge role="system_instruction" label="system instruction" />}
          >
            <StoredValue value={system} />
          </ViewBox>
        </Section>
      )}

      {typeof input === "string" && (
        <Section title="Input">
          <ViewBox key={`${eventId}-input`} raw={input} name="the input" testId="prompt-box-input">
            <StoredValue value={input} />
          </ViewBox>
        </Section>
      )}
      {input != null && typeof input !== "string" && !Array.isArray(input) && (
        <Section title="Input">
          <InteractionInputBox key={`${eventId}-input`} item={input} index={0} testId="prompt-box-input" callNames={callNames} />
        </Section>
      )}
      {Array.isArray(input) && input.length > 0 && (
        <Section title="Input" count={input.length}>
          <div className="space-y-2">
            <Entries key={`${eventId}-input`} of={input} noun="inputs">
              {(item, i) => (
                <InteractionInputBox key={`${eventId}-input-${i}`} item={item} index={i} testId={`prompt-box-input-${i}`} callNames={callNames} />
              )}
            </Entries>
          </div>
        </Section>
      )}

      <GeminiTools tools={tools} stored={content.tools} eventId={eventId} />

      {interaction !== null && (
        <Section title="Response">
          <ViewBox key={`${eventId}-response`} raw={response} name="the response" testId="prompt-box-response">
            <InteractionResponse interaction={interaction} callNames={callNames} />
          </ViewBox>
        </Section>
      )}
      {interaction === null && hasStoredValue(response) && (
        <Section title="Response">
          <ViewBox key={`${eventId}-response`} raw={response} name="the response" testId="prompt-box-response">
            <JsonBox data={response} />
          </ViewBox>
        </Section>
      )}
    </div>
  );
}

/* ---- Rendered response ---- */

function RenderedResponse({
  response,
  provider,
  pluginRow = false,
}: {
  response: unknown;
  provider: string;
  /** Whether the Claude Code plugin reported the event (see PromptViewerProps.clientType). */
  pluginRow?: boolean;
}) {
  if (!response) {
    return <pre className="text-xs text-[var(--muted-text)] whitespace-pre-wrap">{String(response)}</pre>;
  }

  // Plugin-captured tool_call shape: response is an array of content blocks
  // like { type: "tool_result", content: "<stringified JSON>" } or
  // { type: "text", text: "..." } -- not an Anthropic/OpenAI response object.
  if (Array.isArray(response)) {
    if (response.length === 0) {
      return <div className="text-xs" style={{ color: "var(--muted-text)" }}>(no response)</div>;
    }
    return <ToolResponseBlocks blocks={response} pluginRow={pluginRow} />;
  }

  if (typeof response === "string") {
    return <TextOrJson text={response} />;
  }

  if (typeof response !== "object") {
    return <pre className="text-xs text-[var(--muted-text)] whitespace-pre-wrap">{String(response)}</pre>;
  }

  const resp = response as Record<string, unknown>;

  // Extract usage
  const usage = resp.usage as Record<string, unknown> | null | undefined;
  const tokensIn = usage?.input_tokens ?? usage?.prompt_tokens;
  const tokensOut = usage?.output_tokens ?? usage?.completion_tokens;

  // Extract content in the provider's own shape: Anthropic returns
  // content blocks; OpenAI returns choices[0].message with content, its
  // refusal and its calls (tool_calls, or the legacy function_call),
  // shown as the request's messages show them; a Responses call (the
  // sensor's and litellm's) returns its output items.
  let body: React.ReactNode = null;

  if (resp.object === RESPONSES_OBJECT && Array.isArray(resp.output)) {
    body = <ResponsesOutput response={resp} output={resp.output} />;
  } else if (provider === "anthropic") {
    if (Array.isArray(resp.content) && resp.content.length > 0) {
      body = <ContentBlocks blocks={resp.content} />;
    }
  } else {
    const choices = resp.choices as Array<Record<string, unknown>> | undefined;
    const choice = Array.isArray(choices) ? choices[0] : undefined;
    const msg = isPlainObject(choice) && isPlainObject(choice.message) ? choice.message : undefined;
    const calls = msg ? chatCallsOf(msg) : [];
    const refusal = msg ? chatRefusal(msg) : null;
    if (msg && (msg.content || calls.length > 0 || refusal !== null)) {
      body = (
        <div className="space-y-2">
          {msg.content != null && msg.content !== "" && <MessageContent content={msg.content} />}
          {refusal !== null && <RefusalBlock text={refusal} testId="chat-refusal" />}
          <ChatCallBoxes calls={calls} />
        </div>
      );
    }
  }

  return (
    <div>
      {body ?? <JsonBox data={response} />}
      <TokenLine tokensIn={tokensIn} tokensOut={tokensOut} />
    </div>
  );
}

/** A token count with its thousands set apart, or what stands in its place. */
function tokensText(count: unknown): string {
  return isPlainValue(count) ? (count as number).toLocaleString() : compactJson(count);
}

/** The response's token counts, under its body: nothing when it reports
 *  neither. */
function TokenLine({ tokensIn, tokensOut }: { tokensIn: unknown; tokensOut: unknown }) {
  if (tokensIn == null && tokensOut == null) return null;
  return (
    <div className="mt-2 font-mono text-[11px]" style={{ color: "var(--muted-text)" }}>
      {tokensIn != null && <span>Tokens in: {tokensText(tokensIn)}</span>}
      {tokensIn != null && tokensOut != null && <span> · </span>}
      {tokensOut != null && <span>Tokens out: {tokensText(tokensOut)}</span>}
    </div>
  );
}

/* ---- Structured value helpers (tool_use input, tool_result fields) ---- */

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function needsMultiline(v: unknown): boolean {
  if (typeof v === "string") return v.includes("\n") || v.length > 60;
  if (v !== null && typeof v === "object") return true;
  return false;
}

function InlineValue({ value }: { value: unknown }) {
  if (value === null || value === undefined) {
    return <span style={{ color: "var(--muted-text)" }}>(null)</span>;
  }
  if (typeof value === "string") {
    if (value.length === 0) {
      return <span style={{ color: "var(--muted-text)" }}>(empty)</span>;
    }
    return <span style={{ color: "var(--text)" }}>{value}</span>;
  }
  return <span style={{ color: "var(--text)" }}>{String(value)}</span>;
}

function BlockValue({ value }: { value: unknown }) {
  if (typeof value === "string" && value.length === 0) {
    return <span className="font-mono text-[12px]" style={{ color: "var(--muted-text)" }}>(empty)</span>;
  }
  const parsed = typeof value === "string" ? parseJsonContainer(value) : value;
  if (parsed !== null && typeof parsed === "object") {
    return (
      <div data-testid="pretty-json" className="rounded-md p-2" style={{ background: "var(--bg)" }}>
        <SyntaxJson data={parsed} colors={TEXT_SAFE_SYNTAX_COLORS} />
      </div>
    );
  }
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return (
    <pre
      className="rounded-md p-2 font-mono text-[12px]"
      style={{
        background: "var(--bg)",
        color: "var(--text)",
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
        margin: 0,
      }}
    >
      {text}
    </pre>
  );
}

/** ``data``'s fields, each labelled; a field in ``cut`` carries a note
 *  saying how much of it was kept. */
function KeyValueList({ data, cut }: { data: Record<string, unknown>; cut?: ReadonlySet<string> }) {
  const entries = Object.entries(data);
  return (
    <div className="space-y-1.5">
      {entries.map(([key, value]) => {
        const note = cut?.has(key) ? <CutNote value={value} /> : null;
        if (needsMultiline(value)) {
          return (
            <div key={key} className="flex flex-col gap-1">
              <span
                data-testid="kv-label"
                className="font-mono text-[10px] font-semibold uppercase tracking-[0.06em]"
                style={{ color: "var(--muted-text)" }}
              >
                {key}
              </span>
              <BlockValue value={value} />
              {note}
            </div>
          );
        }
        return (
          <div key={key} className="flex items-baseline gap-2 font-mono text-[12px]">
            <span
              data-testid="kv-label"
              className="font-medium"
              style={{ color: "var(--muted-text)" }}
            >
              {key}:
            </span>
            <InlineValue value={value} />
            {note}
          </div>
        );
      })}
    </div>
  );
}

/** "cut at 200 characters", under or after a value the plugin cut. */
function CutNote({ value }: { value: unknown }) {
  return (
    <span data-testid="cut-note" className="font-mono text-[10px] italic" style={{ color: "var(--text-secondary)" }}>
      {describeCut(value)}
    </span>
  );
}

/** A plugin-captured tool call's input. The plugin cuts a long command,
 *  query, pattern or prompt, ends it with "…" and names it in the
 *  ``tool_use`` block's ``truncated`` (``"/command"``): each named field
 *  says how much it kept. An input whose block names none shows as it is. */
function ToolInputFields({ input, pointers }: { input: Record<string, unknown>; pointers: string[] | null }) {
  if (!pointers) return <KeyValueList data={input} />;
  const cut = new Set(Object.keys(input).filter((key) => pointers.includes(childPointer("", key))));
  return <KeyValueList data={input} cut={cut} />;
}

/* ---- Tool response block renderers (a tool_call's Rendered view) ---- */

function ToolResponseBlocks({ blocks, pluginRow }: { blocks: unknown[]; pluginRow: boolean }) {
  return (
    <div className="space-y-2">
      <Entries of={blocks} noun="blocks">
        {(raw, i) => {
          if (isPlainObject(raw) && raw.type === "tool_result") {
            return <ToolResultBlock key={i} block={raw} pluginRow={pluginRow} />;
          }
          return <ContentBlocks key={i} blocks={[raw]} />;
        }}
      </Entries>
    </div>
  );
}

/* A tool_result's content is a string holding the tool's response: its
 * JSON text for a structured response (Bash's stdout and stderr, a
 * Read's file, an Agent's report), or plain text. The Claude Code plugin
 * keeps it within a bound, cutting inside the structure, and names what
 * it cut beside the content (lib/cut-json): the block's ``truncated``
 * lists the JSON Pointer of each cut value, and a cut string ends with
 * "…". Earlier plugin versions stored the JSON text cut mid-way and
 * followed by "…", with no list; such a text is read up to the cut. The JSON view
 * shows the block as stored either way. */

function ToolResultBlock({
  block,
  pluginRow = false,
  depth = 0,
}: {
  block: Record<string, unknown>;
  /** Whether the block is the Claude Code plugin's own (a hook
   *  tool_call's response on a ``claude_code`` row): only then is a
   *  text with no cut list but a trailing "…" its earlier cut form. */
  pluginRow?: boolean;
  /** How many tool results the block is in. */
  depth?: number;
}) {
  const rawContent = block.content;
  const contentString = typeof rawContent === "string" ? rawContent : null;
  const pointers = blockCutPointers(block);

  // Parse nested JSON content so structured fields (stdout, stderr,
  // interrupted, isImage, ...) render as fields rather than
  // escape-encoded soup. JSON nested too deeply to lay out stays text.
  let parsed: unknown = undefined;
  if (contentString != null) {
    try {
      const json: unknown = JSON.parse(contentString);
      if (canIndent(json)) parsed = json;
    } catch {
      parsed = undefined;
    }
  }

  if (Array.isArray(rawContent)) {
    return <ContentBlocks blocks={rawContent} depth={depth + 1} />;
  }

  const cutNote = pointers && parsed !== undefined ? describeCuts(parsed, pointers) : [];

  if (Array.isArray(parsed)) {
    return (
      <div className="space-y-2">
        <ToolResultList items={parsed} />
        {cutNote.length > 0 && <TruncatedNote>{cutNote.join("; ")}</TruncatedNote>}
      </div>
    );
  }

  if (isPlainObject(parsed)) {
    return (
      <div
        data-testid="tool-result-parsed"
        className="space-y-2 rounded-md p-2.5"
        style={{ background: "var(--bg-elevated)" }}
      >
        <ToolResultFields data={parsed} />
        {cutNote.length > 0 && <TruncatedNote>{cutNote.join("; ")}</TruncatedNote>}
      </div>
    );
  }

  // The block names the whole content as cut: a text cut at the bound.
  const cutWhole = pointers?.includes("") ?? false;
  // The plugin's earlier cut form: no list, the JSON text cut and "…".
  // Only the plugin wrote it; a provider's tool result that happens to
  // end with "…" is shown as stored.
  const earlierCutForm = pluginRow && !pointers && contentString?.endsWith(CUT_MARK) === true;
  const recovered = contentString != null && (cutWhole || earlierCutForm) ? readCutResult(contentString) : null;
  if (recovered) {
    return (
      <div
        data-testid="tool-result-recovered"
        className="space-y-2 rounded-md p-2.5"
        style={{ background: "var(--bg-elevated)" }}
      >
        {Array.isArray(recovered.value) ? (
          <ToolResultList items={recovered.value} />
        ) : (
          <ToolResultFields data={recovered.value} />
        )}
        <TruncatedNote>
          the stored output ends at {recovered.storedChars.toLocaleString("en-US")} characters, {recovered.where};
          nothing after it was stored
        </TruncatedNote>
      </div>
    );
  }

  if (contentString != null) {
    // Plain text the plugin cut ends with U+2026 (…). Surface that so the
    // user knows this is the cap, not a render bug.
    const truncated = cutWhole || contentString.endsWith(CUT_MARK);
    return (
      <div data-testid="tool-result-raw">
        <pre
          className="rounded-md p-2.5 font-mono text-[12px]"
          style={{
            background: "var(--bg-elevated)",
            color: "var(--text)",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            margin: 0,
          }}
        >
          {contentString}
        </pre>
        {truncated && (
          <div
            data-testid="tool-result-truncated"
            className="mt-1 font-mono text-[10px] italic"
            style={{ color: "var(--text-secondary)" }}
          >
            … (truncated){cutWhole ? ` ${describeCut(contentString)}` : ""}
          </div>
        )}
      </div>
    );
  }

  return (
    <pre
      className="rounded-md p-2.5 font-mono text-[12px]"
      style={{
        background: "var(--bg-elevated)",
        color: "var(--text)",
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
      }}
    >
      {indentedJson(rawContent)}
    </pre>
  );
}

interface CutResult {
  value: Record<string, unknown> | unknown[];
  /** Where the stored text ends: "inside stdout", "after the last field shown". */
  where: string;
  /** The stored text's length before its mark, in characters. */
  storedChars: number;
}

/** A stored text that is a JSON object or list cut mid-way and followed
 *  by "…" (a long output an earlier plugin version stored, or one whose
 *  structure alone was over the bound), read up to the cut, with the
 *  string it ends in marked as cut. Null when the text is not one, or
 *  holds nothing whole to show. */
function readCutResult(text: string): CutResult | null {
  if (!text.endsWith(CUT_MARK)) return null;
  const head = text.slice(0, -CUT_MARK.length);
  const read = readCutJson(head);
  if (!read || read.complete) return null;
  const size = Array.isArray(read.value) ? read.value.length : Object.keys(read.value).length;
  if (size === 0) return null;
  if (read.cutInString) markCutString(read.value, read.cutPath);
  return {
    value: read.value,
    where: read.cutPath.length > 0 ? `inside ${formatJsonPath(read.cutPath)}` : "after the last field shown",
    storedChars: Array.from(head).length,
  };
}

/** End the string at ``path`` with the cut mark, as the plugin ends a
 *  string it cuts. */
function markCutString(root: unknown, path: JsonPath): void {
  let holder: unknown = root;
  for (const step of path.slice(0, -1)) {
    if (holder === null || typeof holder !== "object") return;
    holder = (holder as Record<string | number, unknown>)[step];
  }
  const last = path[path.length - 1];
  if (last === undefined || holder === null || typeof holder !== "object") return;
  const fields = holder as Record<string | number, unknown>;
  const value = fields[last];
  if (typeof value === "string") fields[last] = value + CUT_MARK;
}

/** The deepest nested object shown as fields; deeper ones show as JSON. */
const TOOL_RESULT_MAX_NESTING = 3;

/** The fields shown as a terminal's output. */
const TERMINAL_FIELDS = new Set(["stdout", "stderr"]);

const fieldTextStyle: React.CSSProperties = {
  background: "var(--bg)",
  color: "var(--text)",
  whiteSpace: "pre-wrap",
  wordBreak: "break-word",
  margin: 0,
};

function FieldLabel({ name, tone = "muted" }: { name: string; tone?: "muted" | "error" }) {
  return (
    <span
      data-testid="kv-label"
      className="font-mono text-[10px] font-semibold uppercase tracking-[0.06em]"
      style={{ color: tone === "error" ? "var(--danger-text)" : "var(--text-secondary)" }}
    >
      {name}
    </span>
  );
}

/** The tallest a terminal block grows before it scrolls, in pixels:
 *  about twenty lines, the height the MCP details give a result. A
 *  plugin output is at most 2000 characters, but a tool_result in a
 *  provider's messages is as long as the tool made it. */
const TERMINAL_TEXT_MAX_HEIGHT_PX = 360;

/** Whether the element ``ref`` holds is taller than its box, so its
 *  text scrolls: measured after render and on every resize of the
 *  element or its parent (a narrower drawer wraps more lines), as
 *  TruncatedText measures its width. False until measured, and where
 *  there is no layout. */
function useScrollsVertically(ref: React.RefObject<HTMLElement | null>, content: string): boolean {
  const [scrolls, setScrolls] = useState(false);
  const check = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const next = el.scrollHeight > el.clientHeight;
    setScrolls((prev) => (prev === next ? prev : next));
  }, [ref]);
  useEffect(() => {
    check();
  }, [content, check]);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => check());
    ro.observe(el);
    if (el.parentElement) ro.observe(el.parentElement);
    return () => ro.disconnect();
  }, [ref, check]);
  return scrolls;
}

/** Text as a terminal shows it, line breaks kept, scrolling past
 *  TERMINAL_TEXT_MAX_HEIGHT_PX; stderr is set apart by the error
 *  colour. A block whose text scrolls is a focusable region named
 *  ``name``, so the keys scroll it too; one that fits is plain text and
 *  stays out of the tab order. A block that holds the focus stays a
 *  region until it loses it: one that stops scrolling under the focus
 *  (a wider drawer) would otherwise drop the focus to the page. */
function TerminalText({ text, name, tone = "muted" }: { text: string; name: string; tone?: "muted" | "error" }) {
  const ref = useRef<HTMLPreElement | null>(null);
  const scrolls = useScrollsVertically(ref, text);
  const [focused, setFocused] = useState(false);
  return (
    <pre
      ref={ref}
      {...(scrolls || focused ? { role: "region", "aria-label": name, tabIndex: 0 } : {})}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
      data-scrolls={scrolls ? "true" : undefined}
      className="rounded-md p-2 font-mono text-[12px] leading-relaxed"
      style={{
        ...fieldTextStyle,
        maxHeight: TERMINAL_TEXT_MAX_HEIGHT_PX,
        overflowY: "auto",
        borderLeft: `2px solid ${tone === "error" ? "var(--danger)" : "var(--border-strong)"}`,
      }}
    >
      {text}
    </pre>
  );
}

/** A labelled text field: a command's stdout or stderr, or any other
 *  multi-line string (a file's content, a fetched page). */
function FieldText({ name, text, testId }: { name: string; text: string; testId: string }) {
  const tone = name === "stderr" ? "error" : "muted";
  return (
    <div data-testid={testId} data-field={name} className="flex flex-col gap-1">
      <FieldLabel name={name} tone={tone} />
      <TerminalText text={text} name={name} tone={tone} />
    </div>
  );
}

function TruncatedNote({ children }: { children: React.ReactNode }) {
  return (
    <div
      data-testid="tool-result-truncated"
      className="font-mono text-[10px] italic"
      style={{ color: "var(--text-secondary)" }}
    >
      … (truncated) {children}
    </div>
  );
}

type TextBlock = Record<string, unknown> & { text: string };

/** The blocks of ``value`` when it is a non-empty list of text content
 *  blocks (an Agent's report); else null. */
function textBlocksOf(value: unknown): TextBlock[] | null {
  if (!Array.isArray(value) || value.length === 0) return null;
  return value.every((b) => isPlainObject(b) && b.type === "text" && typeof b.text === "string")
    ? (value as TextBlock[])
    : null;
}

/** Text content blocks as their texts, each named after the result's
 *  field that holds them (``content``, or ``content 2`` when there are
 *  several), else by its place in the result. */
function TextBlockList({ blocks, field }: { blocks: TextBlock[]; field?: string }) {
  const nameOf = (i: number) =>
    field ? (blocks.length > 1 ? `${field} ${i + 1}` : field) : `text block ${i + 1}`;
  return (
    <div className="space-y-2">
      {blocks.map((block, i) => (
        <TerminalText key={i} text={block.text} name={nameOf(i)} />
      ))}
    </div>
  );
}

/** A result that is a list: text content blocks as their texts, any
 *  other list as JSON. */
function ToolResultList({ items }: { items: unknown[] }) {
  const blocks = textBlocksOf(items);
  return blocks ? <TextBlockList blocks={blocks} /> : <JsonBox data={items} />;
}

/** A value short enough for the compact line of scalar fields. */
function isCompactValue(value: unknown): boolean {
  if (typeof value === "string") return !needsMultiline(value);
  if (Array.isArray(value)) return value.length === 0;
  if (isPlainObject(value)) return Object.keys(value).length === 0;
  return true;
}

function CompactValue({ value }: { value: unknown }) {
  if (Array.isArray(value)) return <span style={{ color: "var(--muted-text)" }}>[]</span>;
  if (isPlainObject(value)) return <span style={{ color: "var(--muted-text)" }}>{"{}"}</span>;
  return <InlineValue value={value} />;
}

/**
 * A tool's structured result, every field as the tool sent it: stdout
 * and stderr as terminal text, text holding JSON pretty-printed, other
 * multi-line text as terminal text,
 * nested objects as fields of their own, a list of text blocks as its
 * texts, other lists and deep objects as JSON, then the scalar fields
 * together on one line.
 */
function ToolResultFields({ data, depth = 0 }: { data: Record<string, unknown>; depth?: number }) {
  const blocks: React.ReactNode[] = [];
  const scalars: Array<[string, unknown]> = [];
  for (const [key, value] of Object.entries(data)) {
    const textBlocks = textBlocksOf(value);
    if (typeof value === "string" && !TERMINAL_FIELDS.has(key) && parseJsonContainer(value) !== undefined) {
      // Text that holds a JSON object or list (a Read of a .json file, a
      // field that carries JSON) is pretty-printed, as every other text
      // box in the viewer does; stdout and stderr stay a terminal's text.
      blocks.push(
        <div key={key} data-testid="tool-result-json-text" data-field={key} className="flex flex-col gap-1">
          <FieldLabel name={key} />
          <BlockValue value={value} />
        </div>,
      );
    } else if (typeof value === "string" && value.length > 0 && (TERMINAL_FIELDS.has(key) || needsMultiline(value))) {
      const testId = TERMINAL_FIELDS.has(key) ? `tool-result-${key}` : "tool-result-text";
      blocks.push(<FieldText key={key} name={key} text={value} testId={testId} />);
    } else if (isCompactValue(value)) {
      scalars.push([key, value]);
    } else if (isPlainObject(value) && depth < TOOL_RESULT_MAX_NESTING) {
      blocks.push(
        <div key={key} data-testid="tool-result-nested" data-field={key} className="flex flex-col gap-1">
          <FieldLabel name={key} />
          <div className="pl-2" style={{ borderLeft: "1px solid var(--border)" }}>
            <ToolResultFields data={value} depth={depth + 1} />
          </div>
        </div>,
      );
    } else if (textBlocks) {
      blocks.push(
        <div key={key} data-field={key} className="flex flex-col gap-1">
          <FieldLabel name={key} />
          <TextBlockList blocks={textBlocks} field={key} />
        </div>,
      );
    } else {
      blocks.push(
        <div key={key} data-field={key} className="flex flex-col gap-1">
          <FieldLabel name={key} />
          <BlockValue value={value} />
        </div>,
      );
    }
  }
  return (
    <div className="space-y-2">
      {blocks}
      {scalars.length > 0 && (
        <div
          data-testid="tool-result-scalars"
          className="flex flex-wrap items-baseline gap-x-3 gap-y-1 font-mono text-[12px]"
        >
          {scalars.map(([key, value]) => (
            <span key={key} className="inline-flex items-baseline gap-1">
              <span data-testid="kv-label" className="font-medium" style={{ color: "var(--text-secondary)" }}>
                {key}:
              </span>
              <CompactValue value={value} />
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
