import { indentedJson } from "@/lib/json-text";

/**
 * SyntaxJson renders a JSON value with key/string/number/boolean
 * coloring. The input data may originate from event payloads which
 * are not under our control, so the JSON-stringified output MUST be
 * HTML-escaped before any regex span-wrapping is applied. Otherwise
 * a string like `<script>` inside an event field would be rendered
 * as raw HTML.
 */
function escapeHtml(str: string): string {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** A quotation mark as escapeHtml writes it. */
const QUOTE = "&quot;";

const BACKSLASH_CODE = 0x5c;
const AMPERSAND_CODE = 0x26;

/** Whitespace and the colon that make the string before them a key. */
const COLON_AFTER = /\s*:/y;

/** A key in escaped JSON text: from its opening quotation mark to after its
 *  closing one, and where the text goes on after the key's colon. */
interface JsonKey {
  start: number;
  end: number;
  next: number;
}

/**
 * The keys of HTML-escaped JSON text: what
 * ``/(&quot;(?:\\.|[^&\\])*?&quot;)\s*:/g`` matches, in one pass. The pattern
 * tries every quotation mark as the start of a key and reads on from each to
 * the next entity that no backslash precedes, so a text that holds JSON, all
 * of its marks inside one long string, is read once per mark: minutes for a
 * megabyte. But every start before that entity ends at that same entity: when
 * the first is no key, none of them is, and the search goes on from there.
 *
 * ``read`` counts the characters gone over, at most the text's length: the
 * tests hold the search to that.
 */
export function findJsonKeys(escaped: string): { keys: JsonKey[]; read: number } {
  const keys: JsonKey[] = [];
  let read = 0;
  let start = escaped.indexOf(QUOTE);
  while (start !== -1) {
    const from = start + QUOTE.length;
    let at = from;
    while (at < escaped.length) {
      const code = escaped.charCodeAt(at);
      if (code === AMPERSAND_CODE) break;
      at += code === BACKSLASH_CODE ? 2 : 1;
    }
    read += at - from;
    const end = at + QUOTE.length;
    COLON_AFTER.lastIndex = end;
    if (escaped.startsWith(QUOTE, at) && COLON_AFTER.test(escaped)) {
      keys.push({ start, end, next: COLON_AFTER.lastIndex });
      start = escaped.indexOf(QUOTE, COLON_AFTER.lastIndex);
    } else {
      start = escaped.indexOf(QUOTE, at);
    }
  }
  return { keys, read };
}

function colorKeys(escaped: string, color: string): string {
  const parts: string[] = [];
  let done = 0;
  for (const { start, end, next } of findJsonKeys(escaped).keys) {
    parts.push(escaped.slice(done, start), `<span style="color:${color}">${escaped.slice(start, end)}</span>:`);
    done = next;
  }
  parts.push(escaped.slice(done));
  return parts.join("");
}

/** The colours of a JSON value's keys, strings, numbers and literals
 *  (``true``, ``false``, ``null``); punctuation is in the secondary text
 *  colour. */
export interface SyntaxColors {
  key: string;
  string: string;
  number: string;
  literal: string;
}

/** The colours every JSON view uses unless it passes its own. */
const DEFAULT_SYNTAX_COLORS: SyntaxColors = {
  key: "var(--event-llm)",
  string: "var(--status-active)",
  number: "var(--event-warn)",
  literal: "var(--text-muted)",
};

/** The same hues in their text-safe shades (themes.css), each 4.5:1 or
 *  better on ``--bg-elevated`` in both themes: the Prompts tab's JSON.
 *  Literals take the primary text colour, which keeps them apart from
 *  the secondary-coloured punctuation in the light theme, where no
 *  second grey passes. */
export const TEXT_SAFE_SYNTAX_COLORS: SyntaxColors = {
  key: "var(--event-llm-text)",
  string: "var(--success-text)",
  number: "var(--warning-text)",
  literal: "var(--text)",
};

/**
 * ``wrap`` breaks long lines at the container's width (indentation
 * kept, a long unbroken string split anywhere) instead of scrolling
 * sideways. ``colors`` picks the highlight colours.
 */
export function SyntaxJson({
  data,
  wrap = false,
  colors = DEFAULT_SYNTAX_COLORS,
}: {
  data: unknown;
  wrap?: boolean;
  colors?: SyntaxColors;
}) {
  // 1. The value's JSON, indented; one nested too deeply for that is
  //    written on one line
  // 2. HTML-escape so any user-controlled `<`, `>`, `&` cannot break
  //    out of the <pre> via dangerouslySetInnerHTML
  // 3. Wrap the *escaped* string's tokens with span tags: the keys by
  //    findJsonKeys, the values by regex. Both operate on the escaped form
  //    (`&quot;` instead of `"`), so they must match the escaped quote. Each
  //    value pattern starts at a colon and stops at the first entity, so it
  //    reads no part of the text twice.
  // indentedJson returns undefined for undefined and functions.
  const escaped = escapeHtml(indentedJson(data) ?? String(data));

  const colored = colorKeys(escaped, colors.key)
    .replace(
      /:\s*(&quot;(?:\\.|[^&\\])*?&quot;)/g,
      (match, val) => match.replace(val, () => `<span style="color:${colors.string}">${val}</span>`),
    )
    .replace(
      /:\s*(\d+(?:\.\d+)?)/g,
      (match, num) => match.replace(num, () => `<span style="color:${colors.number}">${num}</span>`),
    )
    .replace(
      /:\s*(true|false|null)/g,
      (match, val) => match.replace(val, () => `<span style="color:${colors.literal}">${val}</span>`),
    );

  return (
    <pre
      className={
        wrap
          ? "whitespace-pre-wrap font-mono text-[11px] leading-relaxed"
          : "overflow-x-auto whitespace-pre font-mono text-[11px] leading-relaxed"
      }
      style={{ color: "var(--text-secondary)", ...(wrap ? { overflowWrap: "anywhere" } : {}) }}
      data-wrap={wrap ? "true" : undefined}
      dangerouslySetInnerHTML={{ __html: colored }}
    />
  );
}
