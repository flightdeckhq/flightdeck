// The events a directive owes, and the sentence a stopped session is
// refused with, for every coding agent (ARCHITECTURE.md, Plugin > Shared
// modules). contracts/directive_events.json holds the exact events.
//
// ``words`` is what an agent's integration says about itself:
//
//   name          the agent, "OpenCode"
//   integration   what reports it, "OpenCode plugin"
//   stop_effect   what a stop does to the session's further work, a clause
//   warn_outcome  what became of a budget's warning, a clause
//   degrade       what became of a degrade: ``outcome``, a clause for the
//                 policy event; ``result``, the acknowledgement's message;
//                 ``advisory``, true when the model stays what it was
//   after_stop    the sentence after a refusal: how to go on

/** A budget stop's reason; any other stop is an operator's. */
export const BUDGET_EXCEEDED = "token_budget_exceeded";

// What every refusal opens with. It tells the user who refused, and a
// refusal that comes back in the agent's own telemetry is known by it.
const REFUSAL_PREFIX = "Flightdeck: ";

/** Why a session was stopped, as a clause. */
export function stopCause(reason) {
  return reason === BUDGET_EXCEEDED ? "this session reached its token budget" : "an operator stopped this session";
}

/** The sentence a stopped session's model calls, tools and prompts are refused with. */
export function stopRefusal(reason, words) {
  return `${REFUSAL_PREFIX}${stopCause(reason)}. ${words.after_stop}`;
}

function policyDecision(decision, reason) {
  return { policy_id: "server", scope: "server", decision, reason };
}

function event(basePayload, fields) {
  return {
    ...basePayload,
    tool_name: null,
    tool_input: null,
    is_subagent_call: false,
    latency_ms: null,
    has_content: false,
    content: null,
    timestamp: new Date().toISOString(),
    ...fields,
  };
}

/**
 * The events a recorded directive owes, in the order the sensor sends
 * them. A stop's session_end is the last, so an integration that has more
 * to report for the session first can hold that one back.
 */
export function eventsForDirective(directive, basePayload, words) {
  const ack = (result) =>
    event(basePayload, {
      event_type: "directive_result",
      directive_name: directive.action,
      directive_action: directive.action,
      directive_status: "acknowledged",
      result,
    });
  switch (directive.action) {
    case "shutdown":
    case "shutdown_flavor": {
      const out = [ack({ message: `${words.name} session stopped`, reason: directive.reason || "directive received" })];
      if (directive.reason === BUDGET_EXCEEDED) {
        out.push(
          event(basePayload, {
            event_type: "policy_block",
            source: "server",
            reason: directive.reason,
            policy_decision: policyDecision("block", `Token budget exceeded (server policy); ${words.stop_effect}`),
          }),
        );
      }
      out.push(event(basePayload, { event_type: "session_end", close_reason: "directive_shutdown" }));
      return out;
    }
    case "warn":
      return [
        event(basePayload, {
          event_type: "policy_warn",
          source: "server",
          reason: directive.reason,
          policy_decision: policyDecision(
            "warn",
            `Token usage crossed the warn threshold (server policy); ${words.warn_outcome}`,
          ),
        }),
      ];
    case "degrade": {
      const { outcome, result, advisory } = words.degrade;
      return [
        event(basePayload, {
          event_type: "policy_degrade",
          source: "server",
          from_model: basePayload.model ?? null,
          to_model: directive.degrade_to,
          policy_decision: policyDecision(
            "degrade",
            `Token usage crossed the degrade threshold (server policy); ${outcome}`,
          ),
        }),
        ack({ message: result, ...(advisory ? { advisory: true } : {}), to_model: directive.degrade_to }),
      ];
    }
    case "custom":
      return [
        event(basePayload, {
          event_type: "directive_result",
          directive_name: "custom",
          directive_action: "custom",
          directive_status: "error",
          error: `custom directives are not supported by the ${words.integration}`,
        }),
      ];
    default:
      return [];
  }
}
