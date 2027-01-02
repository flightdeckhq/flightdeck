import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { ClientTypePill } from "@/components/facets/ClientTypePill";
import {
  CLIENT_TYPE_COLOR,
  CLIENT_TYPE_LABEL,
  ClientType,
} from "@/lib/agent-identity";
import {
  BADGE_ROW_SURFACES,
  CHILD_LABEL_SURFACES,
  CHILD_ROW_TINT,
  TEXT_SAFE_FLOOR,
  THEMES,
  labelRatio,
  readThemeTokens,
  resolveColor,
  type BadgeRowSurface,
  type Rgba,
} from "./support/theme-contrast";

const TOKENS = readThemeTokens();

/** Every row a client pill sits in: a row at rest, hovered, focused or
 *  selected, on the page, a card or a raised surface (Fleet, its sidebar, the
 *  Events and Agents lists and filters, the palette, the agent drawer); a
 *  sub-agent's row in the Agents list, which has its tint once; and its
 *  swimlane label on Fleet and in the per-agent modal, which has it twice. */
const PILL_ROWS: readonly BadgeRowSurface[] = [
  ...BADGE_ROW_SURFACES,
  ...CHILD_LABEL_SURFACES.map(({ layers }) => ({
    name: `a sub-agent's list row over ${layers[0]}`,
    layers,
  })),
  ...CHILD_LABEL_SURFACES.map(({ name, layers }) => ({ name, layers: [...layers, CHILD_ROW_TINT] })),
];

/** A colour's hue, in degrees. */
function hueOf({ r, g, b }: Rgba): number {
  const max = Math.max(r, g, b);
  const range = max - Math.min(r, g, b);
  const sector = max === r ? (g - b) / range : max === g ? 2 + (b - r) / range : 4 + (r - g) / range;
  return (sector * 60 + 360) % 360;
}

describe("ClientTypePill", () => {
  it("renders the Claude Code label with the claude-code amber brand colour", () => {
    const { getByText } = render(
      <ClientTypePill clientType={ClientType.ClaudeCode} />,
    );
    const pill = getByText(CLIENT_TYPE_LABEL[ClientType.ClaudeCode]);
    expect(pill.style.background).toBe(CLIENT_TYPE_COLOR[ClientType.ClaudeCode].bg);
    expect(pill.style.color).toBe(CLIENT_TYPE_COLOR[ClientType.ClaudeCode].fg);
    // Regression guard: the pill must reference the brand amber
    // (``--claude-code``) rather than the generic violet ``--primary``
    // so it does not collide with the CODING AGENT badge rendered
    // next to it in the Fleet / Investigate tables.
    expect(CLIENT_TYPE_COLOR[ClientType.ClaudeCode].fg).toContain("--claude-code");
    expect(CLIENT_TYPE_COLOR[ClientType.ClaudeCode].fg).not.toContain("--primary");
  });

  it("renders the Sensor label with the cyan colour family", () => {
    const { getByText } = render(
      <ClientTypePill clientType={ClientType.FlightdeckSensor} />,
    );
    const pill = getByText(CLIENT_TYPE_LABEL[ClientType.FlightdeckSensor]);
    expect(pill.style.background).toBe(
      CLIENT_TYPE_COLOR[ClientType.FlightdeckSensor].bg,
    );
    expect(pill.style.color).toBe(CLIENT_TYPE_COLOR[ClientType.FlightdeckSensor].fg);
  });

  it("distinguishes the two client_types by colour (regression guard)", () => {
    // Catches the prior state where both pills rendered identically
    // with neutral text-muted + bg-elevated styles.
    const claude = CLIENT_TYPE_COLOR[ClientType.ClaudeCode];
    const sensor = CLIENT_TYPE_COLOR[ClientType.FlightdeckSensor];
    expect(claude.bg).not.toBe(sensor.bg);
    expect(claude.fg).not.toBe(sensor.fg);
    expect(claude.border).not.toBe(sensor.border);
  });

  it("every client that sends events has a hue of its own, in both themes", () => {
    const sending = [
      ClientType.ClaudeCode,
      ClientType.FlightdeckSensor,
      ClientType.ClaudeAgentSdk,
      ClientType.OpenCode,
      ClientType.Otlp,
    ];
    // Amber and yellow are the closest pair, 18 degrees apart.
    const APART = 15;
    for (const theme of THEMES) {
      const hues = sending.map((c) => hueOf(resolveColor(TOKENS[theme], CLIENT_TYPE_COLOR[c].fg)));
      hues.forEach((hue, i) => {
        for (const other of hues.slice(i + 1)) {
          const gap = Math.abs(hue - other);
          expect(Math.min(gap, 360 - gap), `${theme}: ${sending[i]}`).toBeGreaterThanOrEqual(APART);
        }
      });
    }
    // None is the muted treatment of a type that no client sends yet.
    for (const c of sending) expect(CLIENT_TYPE_COLOR[c]).not.toEqual(CLIENT_TYPE_COLOR[ClientType.Codex]);
  });

  it.each([ClientType.ClaudeAgentSdk, ClientType.OpenCode, ClientType.Otlp])(
    "the %s label reads on its tint on every row a pill sits in, in both themes",
    (clientType) => {
      const { fg, bg } = CLIENT_TYPE_COLOR[clientType];
      const failures: string[] = [];
      for (const theme of THEMES) {
        for (const row of PILL_ROWS) {
          const ratio = labelRatio(TOKENS[theme], fg, bg, row);
          if (ratio < TEXT_SAFE_FLOOR) failures.push(`${theme}, ${row.name}: ${ratio.toFixed(3)}:1`);
        }
      }
      expect(failures).toEqual([]);
    },
  );

  it("the contrast test reads a tint mixed into a colour as a browser mixes it", () => {
    const tokens = new Map([["--ground", "#ffffff"]]);
    expect(resolveColor(tokens, "color-mix(in srgb, #ff0000 20%, var(--ground))")).toEqual({ r: 255, g: 204, b: 204, a: 1 });
    // A translucent side counts by its opacity too.
    expect(resolveColor(tokens, "color-mix(in srgb, #ff0000 50%, rgba(0, 0, 255, 0.5))")).toEqual({ r: 170, g: 0, b: 85, a: 0.75 });
    expect(resolveColor(tokens, "color-mix(in srgb, #ff0000 20%, transparent)")).toEqual({ r: 255, g: 0, b: 0, a: 0.2 });
    expect(() => resolveColor(tokens, "color-mix(in srgb, #ff0000 20%, rebeccapurple)")).toThrow("cannot read the colour");
  });

  it("honours the testId prop for sidebar / table callers", () => {
    const { getByTestId } = render(
      <ClientTypePill
        clientType={ClientType.ClaudeCode}
        testId="my-custom-id"
      />,
    );
    expect(getByTestId("my-custom-id")).toBeTruthy();
  });
});
