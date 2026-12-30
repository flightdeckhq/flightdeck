import type { ReactNode } from "react";
import { ErrorBoundary, ErrorNotice } from "@/components/ui/error-boundary";
import { cn } from "@/lib/utils";

interface PaletteRowBoundaryProps {
  /** The id of the agent, run or event the row shows. */
  recordId: string;
  className?: string;
  children: ReactNode;
}

/** Around one row of the search palette, which is mounted beside the
 *  routed page: a result that cannot be drawn costs its own row. */
export function PaletteRowBoundary({ recordId, className, children }: PaletteRowBoundaryProps) {
  return (
    <ErrorBoundary
      resetKey={recordId}
      fallback={(error) => (
        <div
          className={cn("px-3 py-2", className)}
          // The palette takes Enter for the highlighted result; here it
          // presses "Try again".
          onKeyDown={(e) => {
            if (e.key === "Enter") e.stopPropagation();
          }}
        >
          <ErrorNotice kind="row" {...error} />
        </div>
      )}
    >
      {children}
    </ErrorBoundary>
  );
}
