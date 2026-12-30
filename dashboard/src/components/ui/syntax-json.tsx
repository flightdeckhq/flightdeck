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
  // 3. Regex-wrap the *escaped* string with span tags. The regex now
  //    operates on the escaped form (`&quot;` instead of `"`), so the
  //    patterns must match the escaped quote.
  // indentedJson returns undefined for undefined and functions.
  const escaped = escapeHtml(indentedJson(data) ?? String(data));

  const colored = escaped
    .replace(
      /(&quot;(?:\\.|[^&\\])*?&quot;)\s*:/g,
      (_, key) => `<span style="color:${colors.key}">${key}</span>:`,
    )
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
