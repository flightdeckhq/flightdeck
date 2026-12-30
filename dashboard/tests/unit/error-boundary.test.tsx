import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import {
  DrawerErrorBoundary,
  ErrorBoundary,
  ErrorNotice,
  logRenderError,
} from "@/components/ui/error-boundary";

// The boundary itself: what it shows for an error, when it draws its
// children again, and the one line the root logs.

const CONTENT = "the prompt the client sent";
/** The records that cannot be drawn. */
const broken = new Set<string>();

function Record({ id }: { id: string }) {
  if (broken.has(id)) throw new TypeError(`cannot draw ${CONTENT}`);
  return <p>record {id}</p>;
}

function Part({ id, kind = "part" }: { id: string; kind?: "page" | "part" | "row" }) {
  return (
    <>
      <p>the rest</p>
      <ErrorBoundary resetKey={id} fallback={(error) => <ErrorNotice kind={kind} {...error} />}>
        <Record id={id} />
      </ErrorBoundary>
    </>
  );
}

let logged: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  broken.clear();
  logged = vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  logged.mockRestore();
});

/** As main.tsx mounts the dashboard. */
const mount = (ui: React.ReactElement) => render(ui, { onCaughtError: logRenderError });

describe("ErrorBoundary", () => {
  it("draws its children, and nothing of its own, while they can be drawn", () => {
    mount(<Part id="a" />);
    expect(screen.getByText("record a")).toBeInTheDocument();
    expect(screen.queryByText("This part could not be shown.")).toBeNull();
    expect(logged).not.toHaveBeenCalled();
  });

  it("puts the notice in the children's place and keeps what is around them", () => {
    broken.add("a");
    mount(<Part id="a" />);
    expect(screen.getByRole("alert")).toHaveTextContent("This part could not be shown.");
    expect(screen.queryByText("record a")).toBeNull();
    expect(screen.getByText("the rest")).toBeInTheDocument();
  });

  it("logs the error's name and the component stack once, and never its message", () => {
    broken.add("a");
    mount(<Part id="a" />);
    expect(logged).toHaveBeenCalledTimes(1);
    const line = logged.mock.calls[0]!.join(" ");
    expect(line).toContain("(TypeError)");
    expect(line).toMatch(/\n\s+at Record/);
    expect(line).not.toContain(CONTENT);
  });

  it("names a thrown value that is no Error by its type", () => {
    logRenderError(CONTENT, { componentStack: null });
    expect(logged).toHaveBeenCalledExactlyOnceWith("A part of the page could not be shown (string).");
  });

  it("Try again draws the children once the cause is gone", () => {
    broken.add("a");
    mount(<Part id="a" />);
    broken.clear();
    // The cause being gone is not enough: nothing here says so.
    expect(screen.getByRole("alert")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByText("record a")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("Try again shows the notice again while the cause is there, with the focus on its button", () => {
    broken.add("a");
    mount(<Part id="a" />);
    const button = screen.getByRole("button", { name: "Try again" });
    expect(button).not.toHaveFocus();
    button.focus();
    fireEvent.click(button);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toHaveFocus();
  });

  it("draws the children again when what they show changes, and only then", () => {
    broken.add("a");
    const { rerender } = mount(<Part id="a" />);
    rerender(<Part id="a" />);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(logged).toHaveBeenCalledTimes(1);
    rerender(<Part id="b" />);
    expect(screen.getByText("record b")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps an error of the next thing shown too", () => {
    broken.add("a").add("b");
    const { rerender } = mount(<Part id="a" />);
    rerender(<Part id="b" />);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByText("the rest")).toBeInTheDocument();
    rerender(<Part id="c" />);
    expect(screen.getByText("record c")).toBeInTheDocument();
  });
});

describe("ErrorNotice", () => {
  const notice = (kind: "page" | "part" | "row") => {
    broken.add("a");
    return mount(<Part id="a" kind={kind} />);
  };

  it("a page's notice says so and offers Try again and Reload", () => {
    notice("page");
    const page = screen.getByRole("alert");
    expect(page).toHaveTextContent("This page could not be shown.");
    expect(page).toHaveTextContent("The rest of Flightdeck still works. Try again, or reload the page.");
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Try again", "Reload"]);
  });

  it.each([
    ["part", "This part could not be shown."],
    ["row", "This row could not be shown."],
  ] as const)("a %s's notice offers Try again alone, and names nothing of the error", (kind, text) => {
    notice(kind);
    const shown = screen.getByTestId(`error-notice-${kind}`);
    expect(shown).toHaveTextContent(`${text}Try again`);
    expect(screen.getAllByRole("button")).toHaveLength(1);
    expect(shown).not.toHaveTextContent(/TypeError|cannot draw/);
  });
});

describe("DrawerErrorBoundary", () => {
  it("keeps the drawer's place with the notice and a Close button that closes", () => {
    broken.add("a");
    const onClose = vi.fn();
    const drawer = (id: string | null) => (
      <DrawerErrorBoundary resetKey={id} onClose={onClose} className="z-40">
        {id && <Record id={id} />}
      </DrawerErrorBoundary>
    );
    const { rerender } = mount(drawer("a"));
    expect(screen.getByTestId("drawer-error")).toHaveTextContent("This part could not be shown.");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    rerender(drawer(null));
    expect(screen.queryByTestId("drawer-error")).toBeNull();
    // Opened again on the same record, it is drawn again.
    broken.clear();
    rerender(drawer("a"));
    expect(screen.getByText("record a")).toBeInTheDocument();
  });
});
