import { useEffect, useRef, useState } from "react";
import { useIsPresent } from "motion/react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogTrigger,
  DialogContent,
  DialogTitle,
  DialogClose,
} from "@/components/ui/dialog";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { createDirective } from "@/lib/api";
import { SHUTDOWN_GRACE_PERIOD_MS, SUCCESS_MESSAGE_DISPLAY_MS } from "@/lib/constants";
import { sessionSupportsDirectives } from "@/lib/directives";
import type { Session } from "@/lib/types";
import { useFleetStore } from "@/store/fleet";

interface StopAgentControlProps {
  session: Session;
  /** Puts focus on the open drawer when ``control`` is not in it, and
   *  says whether it did. */
  keepFocusInDrawer: (control: HTMLElement | null) => boolean;
}

/**
 * The run drawer's Stop Agent button, its confirm dialog, the "Shutdown
 * pending" state after it and the message of a stop that failed.
 *
 * Its state is one run's: it renders inside the drawer's panel, which is
 * keyed by run, so a switch to another run mounts another one. The panel
 * switched away from stays mounted while it slides out, still with its
 * dialog, which is why an absent panel closes it.
 */
export function StopAgentControl({ session, keepFocusInDrawer }: StopAgentControlProps) {
  const shuttingDown = useFleetStore((s) => s.shuttingDown);
  const markShuttingDown = useFleetStore((s) => s.markShuttingDown);
  const [killLoading, setKillLoading] = useState(false);
  const [killSent, setKillSent] = useState(false);
  const [killError, setKillError] = useState<string | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement | null>(null);

  // Adjusted during render: a quick return to the run brings this panel
  // back, and must not bring its dialog back with it.
  const isPresent = useIsPresent();
  if (!isPresent && dialogOpen) setDialogOpen(false);

  const isTerminal = session.state === "closed" || session.state === "lost";
  const hasPending =
    session.has_pending_directive || killSent || shuttingDown.has(session.session_id);
  // Hide the Stop Agent button for observer-only sessions (Claude Code
  // and any future hook-based plugin). Those sessions never poll for
  // directives, so the kill switch would silently no-op and mislead
  // the operator. See dashboard/src/lib/directives.ts.
  const showButton = !isTerminal && sessionSupportsDirectives(session);

  // Cleared with the control: a run switch or a closed drawer leaves no
  // timer behind.
  useEffect(() => {
    if (!killSent) return;
    const timer = setTimeout(() => setKillSent(false), SUCCESS_MESSAGE_DISPLAY_MS);
    return () => clearTimeout(timer);
  }, [killSent]);

  async function handleKill() {
    setKillLoading(true);
    setKillError(null);
    try {
      await createDirective({
        action: "shutdown",
        session_id: session.session_id,
        reason: "manual_kill_switch",
        grace_period_ms: SHUTDOWN_GRACE_PERIOD_MS,
      });
      // Mark in the fleet store so every view (not just this drawer)
      // sees the pending shutdown until the session transitions to
      // closed via a WebSocket update.
      markShuttingDown(session.session_id);
      setKillSent(true);
      setDialogOpen(false);
    } catch (e) {
      setKillError((e as Error).message);
    } finally {
      setKillLoading(false);
    }
  }

  return (
    <>
      {showButton &&
        (hasPending ? (
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  size="sm"
                  disabled
                  data-testid="shutdown-pending-indicator"
                  aria-label="Shutdown in progress"
                  className="opacity-80 pointer-events-none animate-pulse"
                  style={{
                    background: "var(--status-lost)",
                    color: "white",
                  }}
                >
                  Shutdown pending
                </Button>
              </TooltipTrigger>
              <TooltipContent>Shutdown in progress</TooltipContent>
            </Tooltip>
          </TooltipProvider>
        ) : (
          <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
            <DialogTrigger asChild>
              <Button
                ref={triggerRef}
                size="sm"
                data-testid="session-drawer-stop-agent"
                className="bg-(--danger) text-white hover:bg-(--danger)/90"
              >
                Stop Agent
              </Button>
            </DialogTrigger>
            <DialogContent
              onCloseAutoFocus={(e) => {
                // Closed by a run switch: its trigger is sliding out.
                if (keepFocusInDrawer(triggerRef.current)) e.preventDefault();
              }}
            >
              <DialogTitle>Stop this agent?</DialogTitle>
              <p className="text-sm text-(--muted-text)">
                The agent will receive the shutdown directive on its next LLM call and terminate gracefully.
              </p>
              <div className="flex justify-end gap-2 pt-4">
                <DialogClose asChild>
                  <Button variant="ghost" size="sm">Cancel</Button>
                </DialogClose>
                <Button
                  size="sm"
                  className="bg-(--danger) text-white hover:bg-(--danger)/90"
                  onClick={handleKill}
                  disabled={killLoading}
                >
                  {killLoading ? "Sending..." : "Stop Agent"}
                </Button>
              </div>
              {killError && (
                <p
                  role="alert"
                  data-testid="session-drawer-stop-error"
                  className="text-xs"
                  style={{ color: "var(--danger)" }}
                >
                  {killError}
                </p>
              )}
            </DialogContent>
          </Dialog>
        ))}
      {/* Once the dialog, which shows it first, is closed. */}
      {killError && !dialogOpen && (
        <span className="text-xs" style={{ color: "var(--danger)" }}>{killError}</span>
      )}
    </>
  );
}
