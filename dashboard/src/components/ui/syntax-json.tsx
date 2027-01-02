import { indentedJson } from "@/lib/json-text";

/**
 * SyntaxJson renders a JSON value with key/string/number/boolean
 * coloring. The input data may originate from event payloads which
 * are not under our control, so the JSON-stringified output MUST be
 * HTML-escaped as it is written. Otherwise a string like `<script>`
 * inside an event field would be rendered as raw HTML.
 */
function escapeHtml(str: string): string {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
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

const QUOTE_CODE = 0x22;
const BACKSLASH_CODE = 0x5c;
const COLON_CODE = 0x3a;
/** Indented JSON has one space between a key's colon and its value. */
const SPACE_CODE = 0x20;

/** A number or a literal, where one starts. */
const SCALAR = /(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|true|false|null/y;

/** A piece of JSON text that is drawn in a colour of its own. */
export interface JsonToken {
  kind: keyof SyntaxColors;
  start: number;
  end: number;
}

/**
 * The coloured pieces of ``text``, JSON as JSON.stringify() writes it: every
 * key, and the string, number or literal that is a key's value. A list's
 * elements keep the text's own colour. What is inside a string is that
 * string, whatever it looks like: a text that holds JSON has no keys.
 *
 * One pass that reads each character once, so a megabyte of text that holds
 * JSON, all of its quotation marks inside one long string, costs no more than
 * any other megabyte.
 */
export function jsonTokens(text: string): JsonToken[] {
  const tokens: JsonToken[] = [];
  // Whether the next value is a key's.
  let afterColon = false;
  let at = 0;
  while (at < text.length) {
    const start = at;
    const code = text.charCodeAt(at++);
    if (code === QUOTE_CODE) {
      for (let c = text.charCodeAt(at); at < text.length && c !== QUOTE_CODE; c = text.charCodeAt(at)) {
        at += c === BACKSLASH_CODE ? 2 : 1;
      }
      const end = ++at;
      if (text.charCodeAt(end) === COLON_CODE) {
        tokens.push({ kind: "key", start, end });
        at = end + 1;
        afterColon = true;
        continue;
      }
      if (afterColon) tokens.push({ kind: "string", start, end });
    } else if (code === SPACE_CODE) {
      continue;
    } else if (afterColon) {
      SCALAR.lastIndex = start;
      const scalar = SCALAR.exec(text);
      if (scalar) {
        at = SCALAR.lastIndex;
        tokens.push({ kind: scalar[1] === undefined ? "literal" : "number", start, end: at });
      }
    }
    afterColon = false;
  }
  return tokens;
}

/** ``text`` as HTML, its pieces in their colours. Every character of it is
 *  there, so what is read or copied from the page is the text itself. */
function colored(text: string, colors: SyntaxColors): string {
  const parts: string[] = [];
  let done = 0;
  for (const { kind, start, end } of jsonTokens(text)) {
    parts.push(
      escapeHtml(text.slice(done, start)),
      `<span style="color:${colors[kind]}">`,
      escapeHtml(text.slice(start, end)),
      "</span>",
    );
    done = end;
  }
  parts.push(escapeHtml(text.slice(done)));
  return parts.join("");
}

/** The colours every JSON view uses unless it passes its own. */
const DEFAULT_SYNTAX_COLORS: SyntaxColors = {
  key: "var(--event-llm)",
  string: "var(--status-active)",
  number: "var(--event-warn)",
  literal: "var(--muted-text)",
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
  // The value's JSON, indented; one nested too deeply for that is written on
  // one line. It is split into its pieces first and each is HTML-escaped as it
  // is written, so no user-controlled `<`, `>` or `&` breaks out of the <pre>
  // through dangerouslySetInnerHTML, and no entity is read as part of the JSON.
  // indentedJson returns undefined for undefined and functions.
  const html = colored(indentedJson(data) ?? String(data), colors);

  return (
    <pre
      className={
        wrap
          ? "whitespace-pre-wrap font-mono text-[11px] leading-relaxed"
          : "overflow-x-auto whitespace-pre font-mono text-[11px] leading-relaxed"
      }
      style={{ color: "var(--text-secondary)", ...(wrap ? { overflowWrap: "anywhere" } : {}) }}
      data-wrap={wrap ? "true" : undefined}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}
