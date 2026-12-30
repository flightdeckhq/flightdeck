import { Component, useEffect, useRef, type ErrorInfo, type ReactNode } from "react";
import { X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** What a boundary hands its fallback. */
interface ErrorFallback {
  /** Draws the part again. */
  onRetry: () => void;
  /** The part failed again after "Try again". */
  retried: boolean;
}

interface ErrorBoundaryProps {
  /** Names what the children show: a route, a run's id, an event's id.
   *  A new value draws the children again after an error. */
  resetKey: string | null;
  /** Drawn in the children's place after an error. */
  fallback: (error: ErrorFallback) => ReactNode;
  children: ReactNode;
}

interface ErrorBoundaryState extends Pick<ErrorFallback, "retried"> {
  failed: boolean;
  resetKey: string | null;
}

/**
 * Keeps an error thrown while its children draw to the children: React
 * removes everything above an error that nothing catches, so one record a
 * client sent in an unexpected shape would otherwise blank the page.
 */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  override state: ErrorBoundaryState = {
    failed: false,
    retried: false,
    resetKey: this.props.resetKey,
  };

  static getDerivedStateFromProps(
    { resetKey }: ErrorBoundaryProps,
    state: ErrorBoundaryState,
  ): ErrorBoundaryState | null {
    return resetKey === state.resetKey ? null : { failed: false, retried: false, resetKey };
  }

  static getDerivedStateFromError(): Pick<ErrorBoundaryState, "failed"> {
    return { failed: true };
  }

  private readonly retry = () => this.setState({ failed: false, retried: true });

  override render(): ReactNode {
    if (!this.state.failed) return this.props.children;
    return this.props.fallback({ onRetry: this.retry, retried: this.state.retried });
  }
}

/**
 * The React root's log line for an error a boundary caught. It takes the
 * place of React's own, which prints the error whole: a message can quote
 * the value it failed on, and that value can be an event's content.
 */
export function logRenderError(error: unknown, info: ErrorInfo): void {
  const name = error instanceof Error ? error.name : typeof error;
  console.error(`A part of the page could not be shown (${name}).${info.componentStack ?? ""}`);
}

const NOTICE_TEXT = {
  page: "This page could not be shown.",
  part: "This part could not be shown.",
  row: "This row could not be shown.",
} as const;

interface ErrorNoticeProps extends ErrorFallback {
  /** What could not be shown. A page's notice also offers "Reload". */
  kind: keyof typeof NOTICE_TEXT;
  className?: string;
}

/** What a boundary shows in place of the part that failed. */
export function ErrorNotice({ kind, onRetry, retried, className }: ErrorNoticeProps) {
  const retryRef = useRef<HTMLButtonElement>(null);
  // A "Try again" that failed again replaced the button that was pressed:
  // the new one takes the keyboard focus, unless it has gone elsewhere.
  useEffect(() => {
    if (retried && document.activeElement === document.body) retryRef.current?.focus({ preventScroll: true });
  }, [retried]);

  if (kind === "row") {
    return (
      <span
        className={cn("inline-flex items-center gap-2 whitespace-nowrap text-xs text-text-secondary", className)}
        data-testid="error-notice-row"
      >
        {NOTICE_TEXT.row}
        <button
          ref={retryRef}
          type="button"
          className="rounded-xs text-text underline focus-visible:outline-hidden focus-visible:ring-1 focus-visible:ring-primary"
          onClick={onRetry}
          data-testid="error-notice-retry"
        >
          Try again
        </button>
      </span>
    );
  }

  return (
    <div
      role="alert"
      className={cn("flex flex-col items-center justify-center gap-3 p-6 text-center", className)}
      data-testid={`error-notice-${kind}`}
    >
      <p className={cn("text-text", kind === "page" ? "text-xl font-semibold" : "text-sm")}>
        {NOTICE_TEXT[kind]}
      </p>
      {kind === "page" && (
        <p className="text-sm text-text-secondary">
          The rest of Flightdeck still works. Try again, or reload the page.
        </p>
      )}
      <div className="flex items-center gap-2">
        <Button
          ref={retryRef}
          variant="outline"
          size="sm"
          className="text-text"
          onClick={onRetry}
          data-testid="error-notice-retry"
        >
          Try again
        </Button>
        {kind === "page" && (
          <Button
            variant="outline"
            size="sm"
            className="text-text"
            onClick={() => window.location.reload()}
            data-testid="error-notice-reload"
          >
            Reload
          </Button>
        )}
      </div>
    </div>
  );
}

interface DrawerErrorBoundaryProps {
  /** The id of the run, event or agent the drawer shows; null while it is
   *  closed. */
  resetKey: string | null;
  onClose: () => void;
  /** The drawer's own z-index class, so its notice stacks as it does. */
  className: string;
  children: ReactNode;
}

/** Around a whole drawer: an error its own parts do not catch leaves the
 *  drawer's panel with the notice and a Close button. */
export function DrawerErrorBoundary({ resetKey, onClose, className, children }: DrawerErrorBoundaryProps) {
  return (
    <ErrorBoundary
      resetKey={resetKey}
      fallback={(error) => (
        <div
          className={cn(
            "fixed right-0 top-0 flex h-full w-[520px] flex-col border-l border-border bg-surface",
            className,
          )}
          data-testid="drawer-error"
        >
          <div className="flex h-14 shrink-0 items-center justify-end border-b border-border px-4">
            <button
              type="button"
              className="flex h-7 w-7 items-center justify-center rounded-sm text-text-muted transition-colors hover:bg-surface-hover"
              onClick={onClose}
              aria-label="Close"
              data-testid="drawer-error-close"
            >
              <X size={16} />
            </button>
          </div>
          <ErrorNotice kind="part" {...error} />
        </div>
      )}
    >
      {children}
    </ErrorBoundary>
  );
}
