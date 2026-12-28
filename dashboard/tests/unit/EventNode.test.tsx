import { describe, it, expect, vi } from "vitest";
import { render, fireEvent } from "@testing-library/react";
import { EventNode, eventIconSize } from "@/components/timeline/EventNode";

describe("EventNode", () => {
  const baseProps = {
    x: 100,
    eventType: "post_call" as const,
    sessionId: "test-sess-1",
    flavor: "test-flavor",
    occurredAt: "2026-04-08T10:00:00Z",
    onClick: vi.fn(),
  };

  function renderNode(props = {}) {
    return render(<EventNode {...baseProps} {...props} />);
  }

  it("renders with LLM color for post_call", () => {
    const { container } = renderNode();
    const node = container.querySelector("[style*='background']") as HTMLElement;
    expect(node).not.toBeNull();
    expect(node.style.backgroundColor).toBe("var(--event-llm)");
  });

  it("renders with tool color for tool_call", () => {
    const { container } = renderNode({ eventType: "tool_call", toolName: "bash" });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    expect(node.style.backgroundColor).toBe("var(--event-tool)");
  });

  it("renders with warn color for policy_warn", () => {
    const { container } = renderNode({ eventType: "policy_warn" });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    expect(node.style.backgroundColor).toBe("var(--event-warn)");
  });

  it("renders with lifecycle color for session_start", () => {
    const { container } = renderNode({ eventType: "session_start" });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    expect(node.style.backgroundColor).toBe("var(--event-lifecycle)");
  });

  it.each(["__proto__", "constructor", "toString", "hasOwnProperty"])(
    "draws an event type named %s, as every object has a member, as any unknown type",
    (eventType) => {
      const { container } = renderNode({ eventType });
      const node = container.querySelector("[style*='background']") as HTMLElement;
      expect(node.style.backgroundColor).toBe("var(--event-lifecycle)");
      expect(node.querySelector("svg")).toHaveClass("lucide-circle");
    },
  );

  it("renders 24px circle by default", () => {
    const { container } = renderNode();
    const node = container.querySelector("[style*='background']") as HTMLElement;
    expect(node.style.width).toBe("24px");
    expect(node.style.height).toBe("24px");
  });

  it("renders 20px circle when size=20", () => {
    const { container } = renderNode({ size: 20 });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    expect(node.style.width).toBe("20px");
    expect(node.style.height).toBe("20px");
  });

  // ---- Placement: centred on x and on the row's centre line ----

  it("shifts vertically only through the class translate; hover is a pure scale", () => {
    const { container } = renderNode();
    const node = container.querySelector("[style*='background']") as HTMLElement;
    // The class carries the one vertical shift (Tailwind 4 emits it as
    // the separate ``translate`` property).
    expect(node.className).toContain("top-1/2");
    expect(node.className).toContain("-translate-y-1/2");
    // At rest there is no inline transform at all, so nothing stacks a
    // second translate on the class's.
    expect(node.style.transform).toBe("");
    fireEvent.mouseEnter(node);
    expect(node.style.transform).toBe("scale(1.25)");
    expect(node.style.transform).not.toContain("translate");
    fireEvent.mouseLeave(node);
    expect(node.style.transform).toBe("");
  });

  it("centres the circle on x: left is x minus half the size", () => {
    const { container } = renderNode({ x: 100, size: 22 });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    expect(node.style.left).toBe("89px");
    const { container: c2 } = renderNode({ x: 0, size: 24 });
    const node2 = c2.querySelector("[style*='background']") as HTMLElement;
    expect(node2.style.left).toBe("-12px");
  });

  it("carries its event and run ids as data attributes", () => {
    const { container } = renderNode({ eventId: "evt-7", sessionId: "sess-9" });
    const node = container.querySelector("[data-event-id]") as HTMLElement;
    expect(node).not.toBeNull();
    expect(node.dataset.eventId).toBe("evt-7");
    expect(node.dataset.sessionId).toBe("sess-9");
    expect(node.dataset.testid).toBe("session-circle-sess-9");
  });

  it("click passes eventId to onClick handler", () => {
    const onClick = vi.fn();
    const { container } = renderNode({ onClick, eventId: "evt-42" });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    fireEvent.click(node);
    expect(onClick).toHaveBeenCalledWith("evt-42");
  });

  // ---- Failed directive icon and tooltip (CHANGE 2) ----

  it("directive_result error renders X icon (not XCircle, not Check)", () => {
    const { container } = renderNode({
      eventType: "directive_result",
      directiveStatus: "error",
    });
    // lucide-react renders icons as <svg class="lucide lucide-NAME ...">
    expect(container.querySelector("svg.lucide-x")).not.toBeNull();
    expect(container.querySelector("svg.lucide-check")).toBeNull();
    expect(container.querySelector("svg.lucide-circle-x")).toBeNull();
  });

  it("directive_result timeout renders X icon", () => {
    const { container } = renderNode({
      eventType: "directive_result",
      directiveStatus: "timeout",
    });
    expect(container.querySelector("svg.lucide-x")).not.toBeNull();
    expect(container.querySelector("svg.lucide-check")).toBeNull();
  });

  it("directive_result success keeps the Check icon", () => {
    const { container } = renderNode({
      eventType: "directive_result",
      directiveStatus: "success",
    });
    expect(container.querySelector("svg.lucide-check")).not.toBeNull();
    expect(container.querySelector("svg.lucide-x")).toBeNull();
  });

  it("directive_result tooltip shows 'RESULT · timeout' on hover", () => {
    const { container, getByText } = renderNode({
      eventType: "directive_result",
      directiveStatus: "timeout",
    });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    fireEvent.mouseEnter(node);
    expect(getByText("RESULT · timeout")).toBeInTheDocument();
  });

  it("directive_result tooltip shows 'RESULT · error' on hover", () => {
    const { container, getByText } = renderNode({
      eventType: "directive_result",
      directiveStatus: "error",
    });
    const node = container.querySelector("[style*='background']") as HTMLElement;
    fireEvent.mouseEnter(node);
    expect(getByText("RESULT · error")).toBeInTheDocument();
  });
});

describe("EventNode in run lanes", () => {
  const baseProps = {
    x: 100,
    eventType: "post_call" as const,
    sessionId: "test-sess-1",
    flavor: "test-flavor",
    occurredAt: "2026-04-08T10:00:00Z",
    onClick: vi.fn(),
  };
  const circle = (container: HTMLElement) =>
    container.querySelector("[data-session-id]") as HTMLElement;

  it("takes an explicit icon size for a circle the lane table lacks", () => {
    const { container } = render(
      <EventNode {...baseProps} size={28} iconSize={17} />,
    );
    const svg = circle(container).querySelector("svg");
    expect(svg).toHaveAttribute("width", "17");
    expect(circle(container).style.width).toBe("28px");
  });

  it("sizes the icon for each lane's circle", () => {
    expect(eventIconSize(24)).toBe(13);
    expect(eventIconSize(22)).toBe(13);
    expect(eventIconSize(20)).toBe(11);
    expect(eventIconSize(18)).toBe(11);
    expect(eventIconSize(12)).toBe(8);
    expect(eventIconSize(10)).toBe(0);
    for (const size of [22, 18, 12]) {
      const { container, unmount } = render(<EventNode {...baseProps} size={size} />);
      expect(circle(container).querySelector("svg")).toHaveAttribute("width", String(eventIconSize(size)));
      unmount();
    }
  });

  it("draws a 10 px circle with no icon", () => {
    const { container } = render(<EventNode {...baseProps} size={10} />);
    expect(circle(container).style.width).toBe("10px");
    expect(circle(container).querySelector("svg")).toBeNull();
  });

  it("centres on its lane and carries it, and the memo re-renders on a lane change", () => {
    const { container, rerender } = render(<EventNode {...baseProps} size={18} lane={0} centrePct={25} />);
    expect(circle(container).style.top).toBe("25%");
    expect(circle(container)).toHaveAttribute("data-run-lane", "0");
    rerender(<EventNode {...baseProps} size={18} lane={1} centrePct={75} />);
    expect(circle(container).style.top).toBe("75%");
    expect(circle(container)).toHaveAttribute("data-run-lane", "1");
    // Without a lane centre the class's top-1/2 places it.
    rerender(<EventNode {...baseProps} size={22} />);
    expect(circle(container).style.top).toBe("");
    expect(circle(container)).not.toHaveAttribute("data-run-lane");
    expect(circle(container).style.width).toBe("22px");
  });

  it("rings the circle whose Live feed row is hovered, and the memo re-renders on it", () => {
    const { container, rerender } = render(<EventNode {...baseProps} size={28} />);
    expect(circle(container)).not.toHaveAttribute("data-linked");
    expect(circle(container).style.boxShadow).toBe("");
    rerender(<EventNode {...baseProps} size={28} linked />);
    expect(circle(container)).toHaveAttribute("data-linked", "true");
    expect(circle(container).style.boxShadow).toContain("var(--accent)");
    rerender(<EventNode {...baseProps} size={28} />);
    expect(circle(container)).not.toHaveAttribute("data-linked");
  });
});
