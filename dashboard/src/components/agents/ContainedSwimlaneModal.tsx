import type { ComponentProps } from "react";
import { X } from "lucide-react";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { ErrorBoundary, ErrorNotice } from "@/components/ui/error-boundary";
import { PerAgentSwimlaneModal } from "./PerAgentSwimlaneModal";

/** The per-agent swimlane modal as the pages and the agent drawer mount
 *  it: an error its rows and drawers do not catch leaves the modal's frame
 *  with the notice, which closes as the modal does, and what opened it
 *  stays. */
export function ContainedSwimlaneModal(props: ComponentProps<typeof PerAgentSwimlaneModal>) {
  const { agent, onClose } = props;
  return (
    <ErrorBoundary
      resetKey={agent?.agent_id ?? null}
      fallback={(error) => (
        <Dialog open={agent !== null} onOpenChange={(o) => !o && onClose()}>
          <DialogContent
            className="flex h-[80vh] w-[80vw] max-w-[80vw] flex-col p-0"
            aria-describedby={undefined}
            data-testid="per-agent-swimlane-modal-error"
          >
            <DialogTitle className="sr-only">Swimlane</DialogTitle>
            <div className="flex shrink-0 justify-end border-b border-border px-4 py-3">
              <button
                type="button"
                className="flex h-7 w-7 items-center justify-center rounded-sm text-text-secondary transition-colors hover:bg-surface-hover"
                onClick={onClose}
                aria-label="Close"
              >
                <X size={16} aria-hidden="true" />
              </button>
            </div>
            <ErrorNotice kind="part" className="flex-1" {...error} />
          </DialogContent>
        </Dialog>
      )}
    >
      <PerAgentSwimlaneModal {...props} />
    </ErrorBoundary>
  );
}
