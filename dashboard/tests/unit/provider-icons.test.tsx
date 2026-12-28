import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { getProviderColor, PROVIDER_ICONS } from "@/components/ui/provider-icons";
import { ProviderIconSvg } from "@/components/ui/provider-icon-svg";
import { ProviderLogo } from "@/components/ui/provider-logo";
import type { Provider } from "@/lib/models";

describe("provider icons", () => {
  it("has a brand mark for every provider simple-icons covers", () => {
    for (const p of ["anthropic", "openai", "google", "mistral", "meta", "deepseek"] as const) {
      expect(PROVIDER_ICONS[p]?.path, p).toBeTruthy();
    }
  });

  it("renders the DeepSeek mark with its label", () => {
    const { container } = render(<ProviderLogo provider="deepseek" />);
    const svg = container.querySelector("svg")!;
    expect(svg).toHaveAttribute("aria-label", "DeepSeek");
    expect(svg.querySelector("path")).not.toBeNull();
  });

  // The Prompts tab and the charts hand over a name that a client sent.
  it.each(["__proto__", "constructor", "toString", "hasOwnProperty"])(
    "draws a provider named %s, as every object has a member, as any without a mark",
    (name) => {
      const provider = name as Provider;
      expect(getProviderColor(provider, true)).toBe("var(--text-muted)");
      const { container } = render(
        <>
          <ProviderLogo provider={provider} />
          <svg>
            <ProviderIconSvg provider={provider} x={0} y={0} size={12} />
          </svg>
        </>,
      );
      expect(container.querySelector("svg")).toHaveClass("lucide-sparkles");
      expect(container.querySelector("svg")).toHaveAttribute("aria-label", name);
      expect(container.querySelector("circle")).not.toBeNull();
    },
  );
});
