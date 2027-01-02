import { readdirSync, readFileSync } from "node:fs";
import { join, relative, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { StateChip } from "@/components/search/StateChip";
import {
  AA_NORMAL_TEXT,
  contrastRatio,
  labelRatio,
  PILL_ROW_SURFACES,
  readThemeTokens,
  resolveColor,
  TEXT_SAFE_FLOOR,
  THEMES,
} from "./support/theme-contrast";

// Secondary text takes --muted-text. The hue --text-muted reads at 2.3 to
// 2.6:1 on the light theme's surfaces, so it colours what is not text: icons
// and icon-only buttons, tints, chart series, and marks of a closed or
// unknown state. This reads src/ for it, so a new text that takes the hue
// fails here; what may take it is listed below.

const SRC = resolve(__dirname, "../../src");
const TOKENS = readThemeTokens();

/** Icon components the hue may colour. */
const ICONS = new Set([
  "ChevronDown",
  "ChevronRight",
  "FileText",
  "Info",
  "Loader2",
  "MessageSquareText",
  "Search",
  "Shield",
  "Sparkles",
  "X",
]);

/** Uses outside an icon component that are not text, by file and a piece of
 *  the line. */
const NOT_TEXT: Record<string, { lines: string[]; is: string }> = {
  "components/analytics/DonutChart.tsx": { lines: ['"var(--text-muted)",'], is: "a series colour" },
  "components/analytics/ParentChildBreakdownChart.tsx": {
    lines: ['"--text-muted",', "stroke="],
    is: "a series colour and the axis lines",
  },
  "components/analytics/ProviderBarChart.tsx": { lines: ["return "], is: "a series colour" },
  "components/analytics/StackedSeriesChart.tsx": { lines: ['"--text-muted",'], is: "a series colour" },
  "components/analytics/TimeSeriesChart.tsx": {
    lines: ['  "var(--text-muted)",', "backgroundColor:"],
    is: "a series colour and its swatch",
  },
  "components/facets/FacetIcon.tsx": { lines: ["style: {", "bg-text-muted"], is: "the icons' colour and a state dot" },
  "components/fleet/SessionStateBar.tsx": { lines: ['key: "closed"'], is: "the closed state's mark" },
  "components/policy/MCPPolicyAuditPanel.tsx": {
    lines: ["transition-colors hover:text-(--text)", "color-mix("],
    is: "a chevron button and a skeleton's tint",
  },
  "components/policy/MCPPolicyEntryTable.tsx": { lines: ["color-mix("], is: "a skeleton's tint" },
  "components/policy/MCPServerDecisionText.tsx": { lines: ["color-mix("], is: "a chip's tint" },
  "components/session/PromptViewer.tsx": { lines: ["roleChip("], is: "a role badge's tint and border" },
  "components/ui/badge.tsx": { lines: ["closed:"], is: "the closed badge's tint" },
  "components/ui/error-boundary.tsx": { lines: ["h-7 w-7"], is: "an icon-only button" },
  "components/ui/info-icon.tsx": { lines: ["cursor-help"], is: "an icon-only button" },
  "components/ui/provider-icons.ts": { lines: ["return "], is: "an icon's colour" },
  "components/ui/provider-logo.tsx": { lines: [], is: "an icon" },
  "lib/agent-status.tsx": { lines: ['"": '], is: "the unknown state's dot" },
  "lib/models.ts": { lines: ["other:", "unknown:"], is: "providers' series colours" },
};

const HUE = /(?<![\w-])(?:--text-muted|(?:placeholder:)?(?:text|bg)-text-muted)(?![\w-])/;

interface Use {
  file: string;
  line: number;
  /** The component or element the use sits on. */
  tag: string;
  text: string;
}

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(path);
    return /\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

function hueUses(): Use[] {
  return sourceFiles(SRC).flatMap((path) => {
    const lines = readFileSync(path, "utf8").split("\n");
    return lines.flatMap((text, i) => {
      if (!HUE.test(text) || /^\s*(?:\*|\/\/|\/\*)/.test(text)) return [];
      const before = [...lines.slice(0, i), text.slice(0, text.search(HUE))].join("\n");
      const tag = [...before.matchAll(/<([A-Za-z][\w.]*)(?=[\s>])/g)].at(-1)?.[1] ?? "";
      return [{ file: relative(SRC, path), line: i + 1, tag, text }];
    });
  });
}

describe("secondary text", () => {
  const uses = hueUses();

  it("never takes the hue that is too faint for text", () => {
    // Enough uses for a broken scan not to pass for a clean one.
    expect(uses.length).toBeGreaterThan(20);
    const onText = uses.filter(
      ({ file, tag, text }) => !ICONS.has(tag) && !NOT_TEXT[file]?.lines.some((piece) => text.includes(piece)),
    );
    expect(
      onText.map(({ file, line, text }) => `${file}:${line}: ${text.trim()}`),
      "text takes --muted-text",
    ).toEqual([]);
  });

  it("lists no use that is gone", () => {
    for (const [file, { lines }] of Object.entries(NOT_TEXT)) {
      expect(uses.some((use) => use.file === file), `${file} no longer uses the hue`).toBe(true);
      for (const piece of lines) {
        expect(uses.some((use) => use.file === file && use.text.includes(piece)), `${file}: ${piece}`).toBe(true);
      }
    }
  });

  it.each(THEMES)("reads at AA on every surface it is drawn on in the %s theme", (theme) => {
    const text = resolveColor(TOKENS[theme], "var(--muted-text)");
    for (const surface of ["--surface", "--bg-elevated", "--bg", "--surface-hover"]) {
      const ratio = contrastRatio(text, resolveColor(TOKENS[theme], `var(${surface})`));
      expect(ratio, surface).toBeGreaterThanOrEqual(AA_NORMAL_TEXT);
    }
  });
});

describe("the search palette's state chip", () => {
  it.each(THEMES)("reads over its tint for an active run in the %s theme", (theme) => {
    render(<StateChip state="active" />);
    const classes = screen.getByText("active").className;
    const text = /(?:^|\s)text-\((--[\w-]+)\)/.exec(classes)![1]!;
    const tint = /(?:^|\s)bg-\[([^\]]+)\]/.exec(classes)![1]!.replaceAll("_", " ");
    for (const row of PILL_ROW_SURFACES) {
      expect(labelRatio(TOKENS[theme], `var(${text})`, tint, row), row.name).toBeGreaterThanOrEqual(
        TEXT_SAFE_FLOOR,
      );
    }
  });

  it("shows any other state in the secondary text colour", () => {
    render(<StateChip state="closed" />);
    expect(screen.getByText("closed")).toHaveClass("text-(--muted-text)");
  });
});
