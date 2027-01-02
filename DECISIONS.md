# Flightdeck Decisions

The decisions a future contributor needs before changing the system:
why a contract, a schema or a trust boundary is shaped the way it is,
and which alternative was rejected so nobody proposes it again.

Record a decision here when it:

- changes a contract: the event payload, an API request or response,
  a wire or file format;
- changes the database schema;
- moves a trust or security boundary (authentication, what is stored,
  what crosses a network); or
- rejects an alternative a future contributor would plausibly propose
  again.

Everything else (implementation choices, plan changes, review notes,
bug write-ups) goes in the PR description and commit body, where `git
log` keeps it next to the change.

Each entry is 10 to 15 lines:

```
## D<next> -- <the decision, as a sentence>

**Date:** YYYY-MM-DD
**Decision:** what the system does.
**Why:** the constraint or evidence that made it the right call.
**Rejected alternative:** what was considered and why it lost.
```

Decisions D001 to D213 are in [DECISIONS-ARCHIVE.md](DECISIONS-ARCHIVE.md),
frozen on 2026-10-27; D-numbers cited in CHANGELOG.md, migrations and
PR history resolve there. Numbering continues from D214. Entries are
never edited once merged: a reversal or an extension is a new entry that
names the one it supersedes in its **Decision** line.

## D214 -- client_type is a registry of nine values with per-type defaults

**Date:** 2026-10-27
**Decision:** `client_type` accepts nine values (ARCHITECTURE, "Client
type registry"), registered before most have an emitter, each with a
label, an expected `agent_type` and defaults for `supports_directives`,
`billing_mode` and tool-error redaction. `contracts/client_types.json`
is the source; parity tests pin every copy. Supersedes D166's flags and
D167's "not described until shipped" clause; narrows D109's Claude Code
fallback to rows with no `client_type`.
**Why:** each integration needs its own value, and the literal sat in a
dozen places; one migration for all nine beats one per integration.
**Rejected alternative:** reusing `flightdeck_sensor` with `framework`
(every query would branch on it); a value per integration as it lands;
a `client_types` reference table (ingestion, the worker and the
dashboard need the defaults too, so it would be one more copy).

## D215 -- The worker, not the plugin's markers, guarantees a call is stored once

**Date:** 2026-10-27
**Decision:** the Claude Code plugin's `post_call` id is
`uuid5(NAMESPACE_FLIGHTDECK, "flightdeck://claude-code/post_call/<message
id>")`, and the worker drops any event whose client-supplied id is
already stored before it adds tokens or touches a session.
**Why:** the plugin's sent-markers live in `$TMPDIR`, which reboots
clear, so a resumed conversation re-sent its history (a quarter of all
Claude Code tokens on one dev box). The first copy stored keeps its
session and billing mode.
**Rejected alternative:** moving the markers to a durable directory
(still per machine, so a replayed or copied transcript or a second
machine still re-sends; the worker check covers every source); a
`message_id` column with a unique index (the event id already carries
the identity, and `events` is keyed on `(id, occurred_at)`).

## D216 -- Clients cut captured content to fit the 1 MiB event limit

**Date:** 2026-10-29
**Decision:** The Claude Code plugin and the Python sensor send no
event body over 768 KiB.
An event over it has the strings of its captured `content` cut, all to
the same largest length that fits, each ending in a visible marker;
when no cut fits, the event is sent without content. Token counts and
metadata are never cut.
**Why:** Ingestion reads 1 MiB of a body and NATS carries 1 MiB per
message, so a larger event was rejected (413 or 400) and its tokens
lost.
13 of 5,332 turns in one dev box's transcripts crossed it.
**Rejected alternative:** raising the ingestion and NATS limits (a long
enough prompt crosses any limit, and the limit bounds how much one
request makes ingestion buffer); dropping the content of an oversized
event outright (loses the part that fits).

## D217 -- A remembered MCP approval records the session's permission mode

**Date:** 2026-10-29
**Decision:** `mcp_policy_user_remembered` carries an optional
`permission_mode`, Claude Code's mode when the approved call ran,
passed through as sent and bounded to 64 characters; ingestion rejects
a non-string or longer value. The plugin records the approval in every
mode.
**Why:** an operator reviewing approvals wants to know whether one was
given in `bypassPermissions` or `auto`. The mode does not change what
the approval means: Claude Code refused a call the plugin's
`PreToolUse` answered `ask` in all of `default`, `acceptEdits`, `auto`
and `bypassPermissions` (2.1.312, `claude -p`), so a call that then
succeeded was approved at a prompt.
**Rejected alternative:** not remembering approvals made in
`bypassPermissions` or `auto`, on the theory that no one was asked
(the probe shows someone always is).

## D218 -- Hook signals are one event type, session_signal, named by `signal`

**Date:** 2026-10-30
**Decision:** a session change that is not a model call, tool call or
policy decision (compaction, model switch, and the notification,
permission, worktree and config hooks to come) is a `session_signal`
event with an open, form-checked `signal` name and a bounded,
metadata-only `signal_data` object; its text is content, sent only
under capture. It replaces the synthetic `tool_call` named
`compact_context` that marked a compaction.
**Why:** Claude Code has some twenty such hooks; one type lets each new
one reach the dashboard with a signal name instead of changes to
ingestion, the workers and the dashboard's type lists. A compaction is
not a tool call, and counting it as one inflated tool-call counts.
**Rejected alternative:** an event type per hook (each one touches every
component); keeping `compact_context` beside the new signal (a
compaction would show twice).

## D219 -- A model call carries the effort it ran at; Claude Code's cost stays an estimate

**Date:** 2026-10-31
**Decision:** LLM events gain an optional `effort` string (the reasoning
effort a coding agent ran the call at, such as Claude Code's `low` to
`max`), bounded like `service_tier`. The Claude Code plugin sends it and
the call's `requestId` (`provider_metadata.request_id`), and no
`cost_reported`.
**Why:** effort drives a call's output length and so its cost, and it is
on every Claude Code transcript turn. Claude Code's own cost appears in
the transcript only as occasional cumulative session totals, so a
per-call figure cannot be derived from it.
**Rejected alternative:** spreading the cumulative `cost-state` totals
over the calls between snapshots; a session-level reported total (list
price even on a subscription).

## D220 -- The Claude Code plugin enforces when the user turns it on

**Date:** 2026-10-31
**Decision:** with the plugin option `enforcement` (or
`FLIGHTDECK_ENFORCEMENT=1`) the plugin is directive-capable: it applies
`shutdown` and token-budget directives through synchronous `PreToolUse`
and `UserPromptSubmit` gates (deny with `continue: false`, block the
prompt) and says so with `context.supports_directives=true`. Off by
default; a `degrade` is advisory; the gate fails open and keeps a stop
it already received.
**Why:** stopping a coding agent mid-session and holding it to a token
budget is the control Flightdeck offers other agents. A synchronous gate
on every tool call costs about 0.2 s, which not every developer wants.
**Rejected alternative:** gating every tool for every user (the latency
for everyone); gating prompts and MCP calls only (a stop would wait for
the next prompt); failing closed (a server outage stops every developer).

## D221 -- A Claude Agent SDK run is its own session, keyed by its Claude Code session id

**Date:** 2026-10-31
**Decision:** the sensor's Agent SDK interceptor reports each `query()`
call or `ClaudeSDKClient` connection as a session whose id is the
Claude Code session id from the SDK's `init` message, under a
`claude_agent_sdk` agent, from the SDK's message stream. It sets
`FLIGHTDECK_SDK_OBSERVED=1` for the CLI, and the Claude Code plugin then
sends nothing but its MCP gate. The sensor applies a directive only to
its own session and that session's sub-agent children.
**Why:** the CLI calls the model itself, so no provider patch sees the
run; under `setting_sources=[]`, the production setting, no plugin loads
either. The Claude Code session id joins the run to its transcript.
**Rejected alternative:** a child session of the sensor's session (an
SDK run is a different agent, by `client_type`); the plugin alone (dark
under `setting_sources=[]`, and labelled a coding session).


## D222 -- A Claude Agent SDK run is controlled through the SDK's hook callbacks

**Date:** 2026-11-01
**Decision:** the Agent SDK interceptor adds `PreToolUse` and
`UserPromptSubmit` callbacks to the run's options, after the caller's
hooks. They apply the run's directives (stop, warn, advisory degrade,
as the Claude Code plugin does) and the MCP Protection Policy, so the
run sets `supports_directives=true`. The sensor's event queue routes a
directive to the run its event belongs to. The plugin, which D221 left
running its MCP gate in an observed run, now does nothing in one.
**Why:** a `PreToolUse` deny is honoured under every permission mode and
needs no process per call; the run's session is the one the dashboard
stops, so the run's own callbacks must answer for it.
**Rejected alternative:** `can_use_tool` (one per run, so it would
replace the caller's); the plugin's gates (absent under
`setting_sources=[]`); `ClaudeSDKClient.interrupt()` for a stop (no
handle for a `query()` run, and the deny already ends the turn).

## D223 -- The worker processes a session's events in stream order

**Date:** 2026-11-01
**Decision:** the NATS consumer fetches with one goroutine and queues
each message on one of the pool's lanes by a hash of its session_id;
a lane processes its queue one at a time, under a processing deadline,
while queued messages are kept in progress. A session's events are
handled in stream order, sessions run in parallel across lanes.
**Why:** each goroutine fetched on its own, so a session's pre_call
could run before its session_start: the row was created without its
capture posture and the call's content dropped. Redelivery and
sequence rules had patched each such ordering as it surfaced.
**Rejected alternative:** redelivering a content event until its
session's posture is known (a delayed event lands after session_end
and is skipped with its tokens); more retries and stub rows per race.

## D224 -- OTLP ingest maps Claude Code's log records; content is opt-in

**Date:** 2026-11-01
**Decision:** ingestion accepts OTLP/HTTP (protobuf and JSON, gzip) and
maps the Claude Code dialect's log records to observe-only `claude_code`
sessions keyed by UUID5 of `session.id`, sub-agents as child sessions
ended by `subagent_completed`. Other dialects, spans and metrics are
counted as rejected; a session the plugin or the Agent SDK reports is not
reported again. Billing defaults to `subscription`, content to off; the
exporter's resource attributes override both.
**Why:** OTLP reaches runs no hook or SDK patch sees, with cost and TTFT.
**Rejected alternative:** spans first (no cost); a server-side capture
policy (none exists, capture stays client-declared); `client_type=otlp`
for Claude Code (loses its defaults); OTLP as enrichment of plugin
sessions; a new `close_reason` (aging already closes them).

## D225 -- Ingestion and the query API accept their public path prefix

**Date:** 2026-11-01
**Decision:** ingestion serves its routes both bare and under `/ingest`,
the query API both bare and under `/api`. The Helm chart's Ingress
forwards `/ingest/...` and `/api/...` unchanged; the compose nginx keeps
stripping the prefix.
**Why:** the chart's Ingress had no rewrite, so every ingest and API call
behind it reached a service that only serves `/v1/...` and got 404. The
chart's `ingress.className` is the operator's choice, and the services
are the one place that works under every controller.
**Rejected alternative:** a rewrite annotation in the chart
(`nginx.ingress.kubernetes.io/rewrite-target` with a capture group): it
is ingress-nginx only, Traefik and the cloud controllers each need their
own form, and regex paths are not portable `pathType: Prefix`. Moving
the routes to `/ingest/v1/...` only would break every client of the
bare paths.

## D226 -- The compose nginx forwards /api and /ingest paths unchanged

**Date:** 2026-11-01
**Decision:** supersedes D225's compose clause: the compose nginx (dev
and prod configs) and the vite dev proxy forward `/api/...` and
`/ingest/...` as sent, as the Helm chart's Ingress does, and the
services strip their prefix.
**Why:** a redirect a service builds from the request as received
(http-swagger reads `RequestURI`) loses a prefix the proxy stripped, so
`/api/docs/` landed on `/docs/index.html`, the dashboard. Forwarding the
path unchanged also sends the services the same path under every
deployment.
**Rejected alternative:** keep stripping in nginx and special-case the
Swagger redirect (one proxy-specific rule per redirecting handler, and
compose would still differ from the chart).

## D227 -- A provider-hosted MCP call's tool_call names its server as server_name

**Date:** 2026-11-01
**Decision:** the sensor's `tool_call` for an OpenAI Responses `mcp_call`
item carries the item's `server_label` as top-level `server_name`, cut
at 256 characters. The event stays a `tool_call`; `server_name` is
metadata and ships with capture off.
**Why:** `server_name` is how every MCP event, the plugin and OTLP name
an MCP server, and the worker projects it and the Events filter reads it
for any event type, so the call is found by server with no new column.
**Rejected alternative:** a `server_label` field (a second name for the
same thing, read by nothing); emitting `mcp_tool_call` (OpenAI's servers
made the call, not the agent's MCP client: no transport, fingerprint or
MCP policy decision applies).

## D228 -- An OpenAI Responses request is stored as instructions and input

**Date:** 2026-11-01
**Decision:** under `capture_prompts`, a Responses call's content stores
`instructions` in `system` and `input` verbatim in `input` (a string or
the input item list, SDK objects dumped as the JSON the SDK sends);
`messages` stays empty.
**Why:** nothing of the Responses request was stored. `input` is the
API's own parameter name and already a JSONB column (embeddings), and
`instructions` is the top-level system text Anthropic's `system` holds.
**Rejected alternative:** rewriting `instructions` and `input` into a
chat `messages` array (normalising one provider's shape into another's,
which content capture never does); a new column (no reader needs one).

## D229 -- OTLP ingest refuses rather than guesses on a bad billing mode or a failed session read

**Date:** 2026-11-01
**Decision:** extends D224. A `flightdeck.billing_mode` outside
`metered`, `subscription` and `local` fails validation for the
session's model calls, named in `partial_success`. A session read that
fails or passes its deadline answers the whole request 503 with
`Retry-After`, publishing and charging nothing.
**Why:** the billing mode decides whether Claude Code's reported cost
counts toward `estimated_cost`, so a typo must be visible. Without the
read the receiver cannot know whether to start the session or whether
the plugin already reports it; event ids are deterministic, so the
exporter's retry is safe.
**Rejected alternative:** defaulting a bad billing mode to
`subscription` (hides the mistake, can mis-bill a metered fleet);
publishing despite a failed read (rows with no capture posture or
context, and possible duplicates of plugin sessions).

## D230 -- A litellm text_completion stores its prompt verbatim in input

**Date:** 2026-11-01
**Decision:** under `capture_prompts`, a `litellm.text_completion` /
`atext_completion` call's content stores the request's `prompt` (a
string, a list of strings or token ids) verbatim in `input`; `messages`
and `system` stay empty. A `litellm.responses` call is stored as D228
stores an OpenAI Responses call.
**Why:** the legacy completion API has no `messages`; `input` is the
existing slot for a request's single non-chat input, stored as sent.
**Rejected alternative:** a synthesized `[{"role": "user", "content":
prompt}]` in `messages` (what litellm sends underneath, but not what the
caller sent; content capture stores the caller's request); a new
`prompt` field (a contract change no reader needs).

## D231 -- Each litellm call is reported by the entry point the caller used

**Date:** 2026-11-01
**Decision:** a nested litellm call passes through only when the outer
mark is set and its caller re-issues the caller's own call (the
responses/completion bridges, the fallback loop): one report, with the
model that answered. A failed fallback attempt gets no `llm_error`; a
non-streamed one the provider billed before failing (a timeout, a
`post_call_rules` rejection) goes unreported. DEGRADE drops a call's
`fallbacks` and `context_window_fallback_dict`.
**Why:** those re-issue the same call; other nested calls are billed on
their own. The degrade target is the only model the policy allows; a
provider's own server-side routing (OpenRouter `models`) is not dropped.
**Rejected alternative:** a broad pass-through (hides billed calls);
reporting each fallback attempt (the loop swallows a policy block).

## D232 -- The dashboard names a session's source from `context.telemetry`; agent rows carry their latest session's telemetry

**Date:** 2026-11-01
**Decision:** a session reported over OTLP (`context.telemetry=otlp`)
shows an `OTEL` pill beside its client pill and "via OpenTelemetry" in
its run drawer; the plugin's reads "via plugin". `GET /v1/fleet`,
`GET /v1/agents` and the agent hits of `GET /v1/search` add `telemetry`,
the latest session's value, to the runtime-context projection; search
session hits add `client_type`.
**Why:** an OTLP session observes only, so its source decides what the
operator can do; agent rows carry no session context to read it from.
**Rejected alternative:** a `client_type` per source (D224 kept
`claude_code` for its defaults); reading it from loaded sessions'
context (the fleet's per-agent sessions omit context, so rows outside
the paginated window would lose the pill); a pill on every source
(noise on the default plugin and sensor rows).

## D233 -- Custom directives are offered only to client types that run custom handlers

**Date:** 2026-11-01
**Decision:** extends D214: the client type registry gains
`runs_custom_directives` (`true` for `flightdeck_sensor` only). The dashboard offers custom
directives (the run drawer's Directives tab, the Fleet trigger) on a
session that supports directives and whose type runs them; Stop stays
gated on `supports_directives` alone.
**Why:** the enforcement-on Claude Code plugin and the Agent SDK
interceptor take stop and budget directives but answer a custom one
with an error result, so offering one was a dead end.
**Rejected alternative:** gating on `supports_directives` (offers the
dead end); a `client_type` string compare in the dashboard (a new
client that runs handlers would need a code change, not a registry
row).

## D234 -- Fleet's agent-row controls are scoped to the agent and fanned out by the API

**Date:** 2026-11-02
**Decision:** extends D058: `POST /v1/directives` accepts `agent_id`
for `shutdown` and `custom`. The API sends one row to each live run of the agent that
can act on it, in one transaction, and returns the count in
`X-Directive-Count`. Fleet's Stop All and its directive trigger use it.
**Why:** a sidebar row is an agent. The dashboard holds only some of an
agent's runs (its five newest and the last day's page), so enumerating
in the browser left live runs running while the dialog said "All".
**Rejected alternative:** `shutdown_flavor` from the agent row (reaches
other agents' runs sharing the flavor); sending one directive per
session the browser holds (misses runs it has not loaded); a new
`/v1/agents/{id}/directives` route (a second way to create a directive).

## D235 -- Directive fan-outs are all-or-nothing; a custom directive's session_id wins over its flavor

**Date:** 2026-11-02
**Decision:** extends D058: every fan-out, by agent or by flavor,
inserts its rows in one transaction, so a failed insert answers 500 with
nothing written. A `custom` directive that carries `session_id` goes to
that session only; a `flavor` beside it only narrows the fingerprint
check.
**Why:** a 201 for a partial set left the operator believing every run
was reached; the Directives page's "Specific run" sends both fields and
was reaching every run of the flavor.
**Rejected alternative:** logging a failed row and answering 201 with the
rest (a silent partial stop); answering the `session_id` + `flavor` pair
with 400 (breaks the Directives page's "Specific run").

## D236 -- A Claude Code turn is retried and sent only under its own session; a resumed sub-agent re-attaches its child

**Date:** 2026-11-02
**Decision:** extends D215, narrowing its whole-transcript recovery. A
turn whose POST failed is sent by a later hook (sub-agent ends too); a
flush sends only turns that ran while its session was current, so one
unsent when its session ends is dropped, never misfiled. A sub-agent's
child, `uuid5(outer session, agent_id)`, is re-attached on each resume.
**Why:** one conversation lost 26 calls (7.63M tokens), 24 of them after
a failed send that was never retried; a re-read after lost markers filed
5 under a later coordinator's child; a resumed child stayed closed.
**Rejected alternative:** late delivery to the old run (changes D212;
pre-0.7.1 plugins' random-id re-sends would count twice); a child keyed
on Claude Code's session id (contradicts D190); a child per resume.

## D237 -- A Claude Code tool event's id comes from its tool_use_id; a failed one is rebuilt from the transcript

**Date:** 2026-11-02
**Decision:** extends D236. The plugin's `tool_call` and `mcp_tool_call`
carry `uuid5(NAMESPACE_FLIGHTDECK, "flightdeck://claude-code/tool_call/<tool_use_id>")`.
A hook records the event as owed before its POST, with only what it
alone knows; after a failed POST a later flush of its session rebuilds
it from that and the transcript, and the worker stores it once (D215).
**Why:** a tool event was sent once with a server-made id, so a failed
POST lost it for good (5 in the forensic conversation) and a re-send
would have stored it twice.
**Rejected alternative:** keeping the hook's payload on disk (puts tool
output in the state directory, which holds no content); rebuilding
every transcript tool use (reports uses no hook reports, such as denied
permissions, and races the hook for the first copy).

## D238 -- A record dated after a closed OTLP sub-agent's end resumes it

**Date:** 2026-11-02
**Decision:** extends D224. A record of a closed sub-agent dated more
than a second after its end (its latest `session_end`, on Claude Code's
clock, unless a later `session_start` is stored: then `ended_at`) gets
a synthetic `session_start` through the attach path, reopening the
row; one dated at or before it, or not dated, starts nothing. Every
request reads its sub-agents' ends.
**Why:** a `SendMessage` resume runs the sub-agent again under its
`agent_id` after `subagent_completed`; its records landed on the closed
row and its tokens were missing from `tokens_used`.
**Rejected alternative:** never restarting a closed sub-agent (loses a
resumed run's tokens); restarting on any record (a late async record
reopens a finished sub-agent); `ended_at` alone (the worker's clock, an
export interval late); trusting the replica cache (another replica may
have published the end).

## D239 -- A SIGTERM / SIGINT handler ends the session on the drain thread and takes no lock

**Date:** 2026-11-02
**Decision:** the sensor's signal handler claims the end of the session
without waiting, hands it to the existing event-queue drain thread, polls
up to 2 s, then passes the signal on; for the default action before
`session_end` is out, the drain thread re-delivers it once it is, by 8 s
after the signal (10.5 s if an event's POST was under way: its retry is
skipped, each shutdown POST is one attempt, and a lock the interrupted
code may hold is waited for 0.5 s at most). A second signal is passed on
at once; an ignored one is left alone.
**Why:** the handler runs on the interrupted frame, which can hold the
session, policy or queue lock (not re-entrant; on Python 3.13 maybe for
good), so `end()` there deadlocked; sensor rule 32 allows no other thread.
**Rejected alternative:** `end()` in the handler (the deadlock); a helper
thread per signal (rule 32; `Thread.start()` takes a lock the interrupted
frame can hold); exiting once the wait runs out (drops a slow session_end).

## D240 -- patch() patches each SDK when the application first imports it

**Date:** 2026-11-02
**Decision:** `import flightdeck_sensor`, `init()` and `patch()` import no
SDK. `patch()` patches an SDK already imported at once, and the others
from a `sys.meta_path` finder that wraps the loader of the seven modules
it covers and patches right after the module runs. The import hook never
waits for the patch lock: it queues the SDK for the thread that holds it.
**Why:** importing every installed SDK cost seconds at startup and made
litellm fetch its price list from GitHub in applications that never used
litellm.
**Rejected alternative:** wrapt's post-import hooks (a runtime
dependency for a sensor that needs only pydantic); replacing
`sys.modules` with a dict that watches writes (touches every import in
the process); the hook waiting for the patch lock (deadlocks against a
`patch()` waiting for that same import).

## D241 -- The worker notifies flightdeck_fleet of every session state change it makes

**Date:** 2026-11-02
**Decision:** the reconciler's stale and lost marks, the reaper's close
and a parent revived by its child each notify `flightdeck_fleet` once
committed, one session per payload (empty event fields for a state-only
change, the synthetic `session_end` for a reaped close). Every hub
broadcast also carries the agent's rolled-up `agent_state`, which the
dashboard shows as the agent's badge.
**Why:** only event writes notified, so a run that died with Fleet open
stayed active in the browser until reload.
**Rejected alternative:** the dashboard applying the worker's thresholds
(a second copy of its constants); one notification per batch (the hub
reads one session per payload); rolling the badge up from the runs a
page loaded (a page holds only an agent's newest runs and last day's).

## D242 -- Events page in (occurred_at, id) order; the keyset cursor names its row

**Date:** 2026-11-02
**Decision:** `GET /v1/events` and `GET /v1/sessions/:id` order events
by `occurred_at`, then `id`, in the requested direction. An optional
`before_id`, the id of the row at the `before` cursor, returns the rows
strictly before that row in this order; `before` alone is unchanged.
**Why:** events often share a timestamp (whole-second client stamps,
the reaper's `session_end` rows sharing one `NOW()`), so ordering by
time alone let an offset page skip or repeat a tied row, and a
timestamp cursor dropped every row tied with the cursor.
**Rejected alternative:** an opaque cursor token (a second paging
contract, and offset pages still need the tiebreaker); paging by a new
sequence or UUIDv7 column (a migration and backfill of every event, and
it orders by arrival, not by the event time the views sort by).

## D243 -- Concurrent runs of one agent split its swimlane row into lanes

**Date:** 2026-11-02
**Decision:** extends D157: one row, one label, 48 px per agent. While runs
overlap in the window the row splits into up to four lanes of circles,
glyphs and a run line; tracks past the fourth share the fourth. A run's
lane is its track (the lowest free at its start whose last segment ended
within one window span) ranked among the tracks in view: sequential runs
share a lane, lanes below move up when a track leaves the window, and a
resumed run's segments may sit in different lanes. No overlap: one line.
**Why:** Claude Code fans out same-role sub-agents (four were seen open at
once), more than two edges can separate; Agent SDK sub-agents stay one run.
**Rejected alternative:** per-run sub-rows or a growing row (D157); a
per-spawn identity (reverses D115, D126); hover-only linking; a 3-lane cap.

## D244 -- Ingestion stores an unknown stream outcome, abort reason or llm_error type as `other` and refuses a negative stream count

**Date:** 2026-11-02
**Decision:** a `streaming.final_outcome`, a `streaming` or `llm_error`
`abort_reason`, or an `llm_error` `error.error_type` outside its
vocabulary is stored as `other`, counted and logged at most once a
second. A wrong type, a non-object `streaming` or `llm_error` `error`, a
negative or fractional `partial_*` or `chunk_count` and a negative
stream timing answer 400, as a negative `tokens_*` does.
**Why:** these are diagnostics a newer client can extend (`other` is the
taxonomy's own fallback), and a 400 would also drop the event's tokens.
A negative count comes from a broken client and would subtract from
totals. Tests pin the taxonomy to every first-party emitter.
**Rejected alternative:** a 400 for an unknown value, as `estimated_via`
and `close_reason` get (drops billed tokens whenever a client is ahead of
the server); storing it as sent (readers meet undocumented values).

## D245 -- A failed stream's billed tokens are stored as its llm_error's token columns and count in every total

**Date:** 2026-11-02
**Decision:** the worker copies an `llm_error`'s `error.partial_tokens_*`
into its `tokens_input` / `tokens_output` / `tokens_total` (when the event
sends no top-level counts). The sensor stamps the call's `billing_mode` on
it; one without (an older sensor) takes the session's latest `post_call`'s,
else the client type's default. Session and agent counters,
the `tokens` metric, `estimated_cost` and the agent summary count those
rows (no backfill); `tokens` and the summary count `embeddings` too.
**Why:** one stored value every reader already sums, the dashboard's
client-side sums included; a failed stream sends no `post_call`. No
recorded reason kept embeddings out of `tokens`.
**Rejected alternative:** reading the payload at query time (every query
parses JSON, and analytics would count old rows the stored counters
never will); a backfill migration (it would add tokens the live rules
skip, such as a call published after its session ended).

## D246 -- OTLP GenAI spans are staged in Postgres and assembled per trace

**Date:** 2026-11-04
**Decision:** extends D224 to Pydantic AI, Strands, OpenAI Agents and
ADK: ingestion stages their spans in Postgres, answering 200 after the
commit; captured content is staged only when declared and deleted on
assembly, the one exception to content living only in `event_content`.
Every ingestion process leases due traces and publishes ordinary events:
each named `invoke_agent` span a session, hand-offs sibling roots, tokens
from the outermost model span, `client_type=otlp`, `provider=otel_genai`;
the worker dates these sessions from their events.
**Why:** spans export when they end, so an agent's span arrives after its
calls, at any replica; session identity, parent and capture are write-once.
**Rejected alternative:** per-replica buffers with a peer ring (a crash
loses 200-acked data); emit-then-reattribute (moves stored events, adds
event types old workers drop); assembly in the worker (a second copy of
the validator); any `gen_ai` scope by operation name (Claude Code's match).

## D247 -- Each staged GenAI record records the assembly that marked it

**Date:** 2026-11-04
**Decision:** `otlp_spans.assembled_in` holds the number of the assembly
that marked a record (the trace's `assembly_count` after it), NULL exactly
while unassembled. An already published agent takes as its parent only an
agent ancestor assembled in the same assembly or an earlier one, so a late
ancestor never re-parents it, in its arrival assembly or any later one.
**Why:** identity, parent and role are written once; without the number, an
ancestor assembled after the agent cannot be told from one assembled with
it once both are marked, and a third assembly re-parented the agent.
**Rejected alternative:** persisting each published session's identity on
the trace row (a second copy of what the mapping derives, kept in step on
every assembly); a stateless rule ignoring unassembled ancestors (holds
only until the ancestor is itself assembled).

## D248 -- The session detail API carries the session's stored capture posture

**Date:** 2026-11-05
**Decision:** `GET /v1/sessions/:id` returns `capture_prompts`, the
`sessions.capture_prompts` column as stored (`true`, `false`, or `null`
before a `session_start` declared it). The Prompts tab keys its disabled
state on it: off or null shows the capture-disabled message; on with no
stored content says the run recorded none.
**Why:** a capture-on OpenTelemetry GenAI run whose framework sent no
content stores no `event_content` row, so a dashboard reading only
whether content exists told the operator capture was off when it was on.
**Rejected alternative:** inferring the posture from `capture_enabled`
(whether any event stored content), which cannot tell capture-off from
capture-on-but-empty.

## D249 -- The worker refuses a malformed session_id at the consumer and caps payload strings in its logs

**Date:** 2026-11-05
**Decision:** the worker's fetch loop terminates, on its first delivery,
an event whose `session_id` is not a canonical UUID, counts it as
`invalid_session_id` and logs it once with the id capped at 64 bytes.
Payload strings in the worker's log lines go through named caps
(`workers/internal/logcap`): ids and the event type at 64 bytes, names at
256, error text at 1 KiB.
**Why:** NATS is a trust boundary of its own; a direct publisher skips
ingestion's validator, and a bad id then failed its `::uuid` cast three
times, logging the whole id (up to NATS's 1 MiB payload) each time.
**Rejected alternative:** re-running ingestion's full validator in the
worker (two copies of the contract that drift apart), and a log handler
that truncates every attribute (it replaces slog's default output format,
which the integration tests and operators read).

## D250 -- The OpenAI patch hooks resources the client builds in its constructor, and the openai floor is 1.26

**Date:** 2026-11-07
**Decision:** on openai before 1.78, whose client assigns `self.chat =
Chat(self)` in `__init__`, the class patch installs a data descriptor for
each resource the client class annotates; it keeps the SDK's resource in
the instance `__dict__` and hands out the sensor proxy while a session is
active. The `openai` extra requires `openai>=1.26`; below it the
interceptor patches nothing and warns once at import. CI tests 1.26.0.
**Why:** the sensor declared `openai>=1.0` while every call on 1.0 to
1.77 went unmetered. 1.26 is the first release whose chat `create` takes
`stream_options`, which the sensor adds to every streamed chat call; on
an older SDK that call raises `TypeError` in the caller's code.
**Rejected alternative:** raising the floor to 1.78 (drops the year of
releases from May 2024 to May 2025, when the hook is small and tested in
CI); keeping 1.0 and skipping `stream_options` there (streamed calls
would report no usage, so they could not be metered).

## D251 -- A failed tool_call counts on every per-session and per-agent error count, and a plugin MCP server's flattened key reads as its colon key

**Date:** 2026-11-07
**Decision:** an error event is an `llm_error` or a `tool_call` whose
`payload.error` is an object, one predicate for `error_types[]`, the
`error_type` filter and the agent summary's `errors`; a failed
`mcp_tool_call` stays on `mcp_error_types[]`. The `mcp_server` facet
reads `plugin_<plugin>_<server>` as `plugin:<plugin>:<server>`, and a
filter on the colon key matches both. Extends D190.
**Why:** a plugin tool failure is stored as a `tool_call` with an error
block (D190), so counting only `llm_error` hid it from those counts.
**Rejected alternative:** a migration rewriting the old key (it edits
stored events, and an older plugin still posting recreates them);
counting MCP failures in `errors` (JSON-RPC taxonomy, not the LLM one).

## D252 -- The Prompts view tells a Responses call and a legacy completion by the stored response's `object`

**Date:** 2026-11-07
**Decision:** `PromptViewer` renders a call's stored `input` as a
Responses request (`instructions`, input items) when the stored response's
`object` is `"response"`, and as a legacy completion's `prompt` when it is
`"text_completion"`. Without either (a stream that stored no response
snapshot), the input is not shown there.
**Why:** the provider sets `object` on every response it returns, so the
marker is already in every stored row. The content's shape alone (no
`messages`, an `input`) is shared with embeddings calls, and the viewer
gets only the event id.
**Rejected alternative:** a sensor-stamped `api` field in the content
envelope (a contract change that leaves every stored row unmarked);
guessing from the shape of `input` (an embeddings call's string list
would render as a Responses input).

## D253 -- Ingestion owns the FLIGHTDECK stream and bounds it by age and size, discarding the oldest

**Date:** 2026-11-07
**Decision:** ingestion creates the stream, or updates it in place at
startup, with limits retention, discard-old, a max age (default 72 h),
a max size (default 5 GiB) and a replica count (1 in compose; under Helm
3 on a cluster of 3 or more servers). The workers only wait for it. An
update NATS refuses is logged and the stream is used as it is.
**Why:** the stream kept every event (1.4 GB on a dev stack in ten
weeks). Under limits retention a full stream holds processed messages,
so discard-new would refuse every publish once full. The cost: events
still unprocessed are lost when the workers are down past the age limit
or behind by more than the size limit.
**Rejected alternative:** interest or work-queue retention (a message
published before the workers' consumer exists is dropped at once);
discard-new (stops ingestion at steady state); both services
reconciling (they fight over settings across a version skew).

## D254 -- An omitted `to` leaves the sessions and events listings without an upper bound

**Date:** 2026-11-07
**Decision:** `GET /v1/sessions` and `GET /v1/events` bound `started_at` or
`occurred_at` from above only when the request carries `to`; a zero-time `to`
is a 400. The agent summary and `/v1/analytics` keep the API-clock end: they
are polled windowed aggregates, so a row dated ahead lands on the next poll.
**Why:** Postgres stamps `started_at`; `occurred_at` is the client's time,
accepted up to five minutes ahead. When the API's clock read behind, a fresh
session or event fell outside the range; a dev clock stepped back ~2 s every
few minutes emptied the state-sort integration test's listing.
**Rejected alternative:** defaulting `to` to Postgres's `NOW()` (it can still
read behind the client, and a stepped-back database drops its own rows); a
grace margin on the API's clock (a guessed bound a larger skew breaks).

## D255 -- The ingestion and query APIs time requests by route pattern and serve the histogram on a listener of their own

**Date:** 2026-11-07
**Decision:** (extends D198) both APIs record
`flightdeck_http_request_duration_seconds` by route pattern, bounded
method and status class, served at `GET /metrics` on an unauthenticated
port of their own (9103, 9104) that compose does not publish, nginx does
not route and Helm lists only on headless `-metrics` Services.
**Why:** the pattern keeps ids out of label values; a separate port keeps
an auth-free endpoint off the public edge, and the services stay free of
the Prometheus client library, as the workers are.
**Rejected alternative:** `/metrics` on the API port behind a token or an
nginx deny (one routing slip exposes it); raw paths as the label (a
series per session id); prometheus/client_golang (a dependency for one
family).

## D256 -- The sensor wraps a framework natively only where control or uncovered structure is at stake; OTLP covers observation

**Date:** 2026-11-07
**Decision:** a framework gets a native sensor wrap when it adds what the
OTLP GenAI path cannot: in-band enforcement per child, live events and no
exporter setup, or structure no mapped dialect reports. Native wraps: Google
ADK, OpenAI Agents SDK, Microsoft Agent Framework, LlamaIndex, Deep Agents.
Pydantic AI and Strands keep OTLP for structure (their SDK calls are metered
natively). Agno, Haystack, smolagents: labels only, demand-ranked (#278).
Bedrock Converse is deferred (#277; D178 stands); its PromptViewer branch
is approved for that work.
**Why:** OTLP sessions are observe-only and appear after the run ends; the
SDK patches already meter every framework on Anthropic, OpenAI or litellm.
**Rejected alternative:** native wraps for every framework (patching risk
where OTLP already gives structure); OTLP only (no control, no live view).

## D257 -- The sensor's framework labels are the GenAI dialect's, `autogen` is Microsoft's line, and a framework imported after init() is detected later

**Date:** 2026-11-07
**Decision:** sensor framework labels match the OTLP GenAI dialect's; the
Agent SDK interceptor sends the bare `claude_agent_sdk`. The `autogen` import name
reports `ag2`; `autogen` means `autogen_agentchat` / `autogen_core`, or
AutoGen 0.2 (`pyautogen` < 0.3, `autogen-agentchat` < 0.4). While a
session's framework is unknown the sensor re-runs the classifiers when it
builds an event and `sys.modules` has grown; the worker fills a null
`sessions.framework` from a later event and appends the label to
`context.frameworks[]`. The analytics `framework` dimension groups by the
label before the `/`. Existing rows are not backfilled.
**Why:** the analytics dimension merges sensor and OTLP rows only on equal
labels, and one framework must not split by version or import order.
Under D240 an app importing its framework after `init()` was null.
**Rejected alternative:** importing frameworks at `init()` (D240's cost); a
scan per event; a second `session_start` (a re-attachment); a versioned
list on the wire (a payload change); a backfill (AG2/AutoGen is not stored).

## D258 -- The sensor reports a framework hand-off as the GenAI dialect's `agent_handoff` session_signal

**Date:** 2026-11-07
**Decision:** extends D218 and D246 to the sensor.
`Session.emit_agent_handoff` posts a `session_signal` with
`signal=agent_handoff` and `signal_data` `{from, to}` (agent names,
trimmed, cut to 256 bytes at a UTF-8 boundary, left out when unknown) on
the session of the agent handing off, with no model, tokens or content
under any capture setting. It posts synchronously, in one 2-second
attempt, so it reaches ingestion before a child's `session_end` without
holding the agent long. Ingestion, the worker and the dashboard are
unchanged.
**Why:** the ADK and OpenAI Agents wraps should store what the OTLP
receiver stores, so one hand-off reads the same from either source.
**Rejected alternative:** a dedicated `agent_handoff` event type (a second
shape for one fact); carrying the handed-over input as content (it is
already on the transfer's `tool_call` and the next call); posting through
the event queue (a child's synchronous `session_end` can overtake it).

## D259 -- The OpenAI Agents SDK wrap opens a child per agent, keeps model calls on the sensor's session, and reports guardrails as `guardrail_tripwire`

**Date:** 2026-11-07
**Decision:** corrects D256's "enforcement per child": the CrewAI,
LangGraph and OpenAI Agents wraps keep model, tool and MCP events on the
sensor's session, so enforcement is per session. The OpenAI Agents wrap
(`AgentRunner.run` / `run_streamed`, composite run hooks, the guardrails'
`run`) opens a child per agent, nests an agent used as a tool under its
caller's child, and stores the conversation id as
`context.gen_ai_conversation_id`. A fired guardrail posts the
`guardrail_tripwire` session_signal, `signal_data` `{guardrail, kind,
agent}`, names only, as D258's hand-off is posted.
**Why:** directives are delivered on the event's session id; moving model
calls to children needs an ingestion fallback first.
**Rejected alternative:** a tracing processor (silent with tracing off,
swallows exceptions); `llm_error` or `policy_block` for a guardrail (not a
model failure or a Flightdeck policy); per-child attribution now.

## D261 -- Flightdeck ships as one binary: the three services in-process, NATS and the dashboard embedded, one topology everywhere

**Date:** 2026-11-07
**Decision:** `flightdeck` (root module, `cmd/flightdeck`) runs ingestion,
the workers and the query API in one process behind one listener
(default `127.0.0.1:4000`): `/` is the embedded dashboard, `/ingest/*`
and `/api/*` reach the two muxes, bare `/v1/*` is not served. NATS runs
embedded (JetStream, no port, store under the data dir) unless
`--nats-url` names a server; migrations are embedded and run at start.
Each service exports an `app` package (`Run`, `Handler`) the binary
composes. On loopback the dev token works; elsewhere or with `--domain`
(TLS via ACME) an `ftd_` token is minted once into `<data>/secrets.json`.
**Why:** the try-it path was the contributor path (clone, compile seven
containers, 5-15 minutes); one process, nothing to configure, one topology.
**Rejected alternative:** an all-in-one container under supervisord (a
second topology, Docker-only); better per-service images (no laptop or
Windows path); nginx as the edge (three routes and autocert replace it).

## D262 -- SQLite is the default storage, Postgres the second backend, behind one `storage` boundary

**Date:** 2026-11-07
**Decision:** the Go services open their database through the `storage`
module: `sqlite://<path>` (default; pure-Go `modernc.org/sqlite`) or
`postgres://…` (pgx as a `database/sql` driver), a `Dialect` for the SQL
that differs and a per-dialect query set where a store differs beyond
it, a `Bus` in place of direct LISTEN/NOTIFY, and embedded migrations in
pairs (SQLite starts from a baseline equal to Postgres 000036).
**Why:** one binary with nothing to install needs an embedded store; the
Helm / multi-instance path still needs Postgres; one boundary keeps the
two from drifting.
**Rejected alternative:** SQLite only (loses the Helm scale path);
embedded Postgres (a 40 MB download and a child process to manage); a
query builder or ORM (hides the SQL the stores are tuned on).

## D263 -- One release pipeline ships the binary through goreleaser; the per-service images retire

**Date:** 2026-11-08
**Decision:** a version tag builds the `flightdeck` binary for `linux`,
`darwin` and `windows` on `amd64` and `arm64` with goreleaser and
publishes it as GitHub release archives with `checksums.txt`, a formula
in `flightdeckhq/homebrew-tap` (stable tags only), platform wheels on
PyPI as `flightdeck-cli` (`flightdeck` is an unrelated project), and one
multi-arch Docker image `flightdeckhq/flightdeck`. `install.sh` and
`install.ps1` download from the release and verify the checksum. The
four per-service images (`flightdeck-ingestion`, `-workers`, `-api`,
`-dashboard`) are no longer published; a from-scratch install gate runs
every channel on fresh runners after each release.
**Why:** one artifact per platform is what the one-binary topology
promises; maintaining both image sets would keep the old topology alive.
**Rejected alternative:** a Homebrew cask (no `brew services` stanza,
which the formula's background mode needs); a PEP 541 transfer of the
`flightdeck` PyPI name (months, uncertain); maturin or a native build for
the wheels (the binary is prebuilt, the wheel only carries it); keeping
the per-service images for one deprecation release (no external users).

## D264 -- The sensor defaults to the local control plane and its dev token, on loopback only

**Date:** 2026-11-08
**Decision:** `flightdeck_sensor.init()` takes no required arguments.
`server` resolves kwarg, then `FLIGHTDECK_SERVER`, then
`http://localhost:4000/ingest`; `token` resolves kwarg, then
`FLIGHTDECK_TOKEN`, then `tok_dev`, and the token default applies only
when the server was defaulted too and its host is loopback. init logs one
WARNING when the dev token is in use. A server given by kwarg or
environment without a token raises `ConfigurationError` (a `ValueError`)
naming both variables; the sensor never sends `tok_dev` to a server the
caller chose.
**Why:** the quickstart is `pip install flightdeck-sensor`, `init()`,
`patch()` against the `flightdeck` binary, which accepts `tok_dev` only
when bound to loopback; the sensor's gate mirrors the server's, so the
pair works on one machine and nowhere else.
**Rejected alternative:** default the token whenever the server is
loopback (a remote reverse tunnel on `localhost` would receive `tok_dev`
silently; the caller chose that server and must choose the token); keep
both arguments required (the quickstart stays at two values the user has
to look up for a stack that already prints them).

## D265 -- A stopping worker finishes the message each lane is processing

**Date:** 2026-11-11
**Decision:** when the workers stop (a signal, the `flightdeck` binary
shutting down) each lane processes its message in flight to the end,
under its own ten-second deadline, and acknowledges it. Messages still
queued in a lane are not started; the stream redelivers them.
**Why:** a call is several statements (the session's counters, then the
event row). Cancelled between them it was redelivered and counted
twice: a stop under load left a session at 315 tokens for 300 sent.
**Rejected alternative:** cancel the work in flight for a faster stop
(it miscounts, and the stop is bounded by the message deadline anyway);
one transaction per message (the handlers also read and publish through
other connections; a larger change than this defect needs).

## D266 -- Docker Compose runs the one image: one container on SQLite, published on loopback, the token read from the origin

**Date:** 2026-11-12
**Decision:** `docker/docker-compose.yml` is one `flightdeck` service:
SQLite on a named volume, the port published on `127.0.0.1`, a compose
project of its own name. `docker-compose.postgres.yml` adds a Postgres
whose password is required. The container's first start mints the
token, which users read from `/runtime-config.json`. The seven
per-service compose services, the production and E2E overlays and
`docker/nginx` are gone.
**Why:** D261's one topology. The origin serves the dashboard token, so
publishing it is the operator's choice, and the start-up block shows the
token in full only once.
**Rejected alternative:** publishing on every interface; a compose
healthcheck (nothing in the distroless image can run one); a default
Postgres password; a bind-mounted `secrets.json` (the image's user
cannot write a host directory it does not own).

## D267 -- The contributor dev stack is the binary from source beside one Postgres container

**Date:** 2026-11-12
**Decision:** `make dev` builds `cmd/flightdeck` with the dashboard
embedded and runs it on `127.0.0.1:4000` against the Postgres container
of `docker/docker-compose.dev.yml` (project `docker`, the existing
`docker_postgres_data` volume); `make dev DB=sqlite` runs it alone. The
three services as containers remain only as the split test stack
(`docker-compose.split.yml`), for the tests that pause the worker.
**Why:** contributors test the topology users run, and a dev database
survives the switch: project, volume and Postgres service are unchanged.
**Rejected alternative:** the seven containers as the dev stack (a
second topology); the binary in a container (a published port is not
loopback, so no dev token); SQLite as the dev default (the E2E seeder
writes Postgres SQL); a NATS container (one Go package needs a server,
which `scripts/go-db-tests.sh` starts); a hook that pauses the
in-process workers (test-only code in the product).

## D268 -- The Helm chart runs the one image as a StatefulSet, more than one pod only on Postgres and a shared NATS

**Date:** 2026-11-12
**Decision:** one StatefulSet of `flightdeckhq/flightdeck`, a volume per
pod; one pod on SQLite and the embedded bus by default. More than one
replica, or the HPA, is refused without a Postgres and a shared NATS.
**Why:** a SQLite file has one process (D262) and each embedded bus is
its own, so several pods on either would split the data behind one
Service with no error.
**Rejected alternative:** a Deployment (one claim serves one pod; a
rolling update meets the old pod's data-dir lock); scaling on SQLite
with a warning; the volume's root as the data dir with plain `fsGroup`
(the kubelet widens `secrets.json`, which the binary then refuses).
**Also:** an upgrade onto another database is refused (the chart moves no
data); every secret may come from the operator's Secret, `{name, key}`.

## D269 -- The installers are served from the project's domain, as copies CI keeps identical

**Date:** 2026-11-12
**Decision:** the documented install command is `curl -fsSL
https://flightdeck-hq.com/install.sh | sh` (`irm
https://flightdeck-hq.com/install.ps1 | iex` on Windows). GitHub Pages
serves `docs/` of `main` there, so `docs/install.sh` and
`docs/install.ps1` are byte-for-byte copies of the root installers:
`scripts/check-installer-copies.sh` fails CI when one differs, and the
install gate requires the site to serve the tag's script before it runs
it. The raw GitHub address stays documented as the fallback.
**Why:** the README's promise is one short command. What is installed
is unchanged: the script still downloads only from the GitHub release
and verifies the checksum (and the signature with cosign). The script
is `main` at both addresses and signed at neither; the site adds the
domain's DNS record and its Pages binding to what a user trusts for it.
**Rejected alternative:** a redirect from the site to the raw file
(Pages serves static files only, and curl does not follow an HTML
redirect); keeping only the raw address (it works, at 89 characters
where the short command is 52).

## D270 -- An operator can supply the dashboard token; it is stored and served as a minted one is

**Date:** 2026-11-12
**Decision:** beyond loopback the token comes from the file
`FLIGHTDECK_DASHBOARD_TOKEN_FILE` names, else `FLIGHTDECK_DASHBOARD_TOKEN`,
else is minted. A value not shaped like a minted token stops the start.
It is stored as a row named after its prefix, salted with a value derived
from it so every instance writes one row, and served as a minted one is.
An earlier supplied token stays valid until revoked: the deliberate
default, since a rolling update's old pods still serve it.
**Why:** instances on one Postgres each minted their own token, and none
could be known before the first start.
**Rejected alternative:** revoking the earlier token (401s the old pods);
a rotate setting (restart and revoke do it); refusing a world-readable
file (secret mounts are 0644 / 0444); a random salt (two rows).

## D271 -- The binary checks the Host of every request on loopback, with --domain and with a list

**Date:** 2026-11-12
**Decision:** every request passes a `Host` check before any route,
except on a listen beyond loopback with no `--domain` and no
`--allowed-hosts` (`FLIGHTDECK_ALLOWED_HOSTS`; `*` turns it off). IP
addresses, `localhost`, the domain and the list are answered, ports not
compared; anything else gets 421 naming the host and the setting. The
fleet stream refuses (403) a foreign browser `Origin` in every mode. The
image sets the list to `localhost`.
**Why:** `/runtime-config.json` hands out the dashboard token with no
credential, so a DNS-rebinding page could read it from a loopback-only
instance; such a page always uses its own name, never an address.
**Rejected alternative:** enforcing on every listen (locks out a LAN or
proxy name the binary cannot know); comparing ports (forwards change
them); guarding only that file (the page then calls the API).

## D272 -- A cut tool input is listed beside the tool_use block's input, as JSON Pointers

**Date:** 2026-11-14
**Decision:** a `tool_use` content block whose input the plugin cut
carries `truncated` next to `input`: an array of RFC 6901 JSON Pointers,
relative to `input`, one per value that ends with `…` because it was
cut (`{"type": "tool_use", "name": "Bash", "input": {...}, "truncated":
["/command"]}`). The sanitized `input` and the event's `tool_input`
string hold the tool's own keys only. `signal_data.truncated` stays a
comma-separated list: `signal_data` is Flightdeck's own structure.
**Why:** the list describes the value, not the tool call. Inside the
input it read as a tool argument in the dashboard's argument list and in
`tool_input`, and a tool with an argument named `truncated` would lose
it. Pointers name nested values and escape any key.
**Rejected alternative:** a `truncated` key inside the tool's own
input.

## D273 -- A resent session_start is attached once: its event id is the idempotency key

**Date:** 2026-11-14
**Decision:** ingestion records each `session_start` event id it attaches
in `session_start_receipts`, in the attach transaction, with the session
and the answer. A copy (same id, same session) revives nothing, writes no
attachment and gets the first copy's `attached`; the row keeps the lowest
stream sequence of the copies. Copies are still published; the worker
stores the event once. A start reusing another session's id is attached
as an id-less start is, unrecorded. Receipts live 50 hours.
**Why:** a client that gives up on a slow answer resends; the attach ran
at ingestion before the worker could drop the copy, so a session started
once showed an attachment per resend.
**Rejected alternative:** looking the id up in the events table (racy);
an id column on `session_attachments` (a first start writes no row);
refusing a clashing id with a 4xx (drops the event over a side effect).

## D274 -- A cut tool output is cut inside its structure and listed beside the tool_result content

**Date:** 2026-11-14
**Decision:** extends D272 to `tool_result` blocks. The plugin keeps a
tool's response to 2000 characters by cutting inside its structure:
every string and list longer than one common length is cut to it, so
the stored `content` stays the response's JSON text. The block lists
each cut value in `truncated`, as RFC 6901 Pointers into the parsed
`content` (`["/stdout"]`); `[""]` when the content is a text cut at the
bound (a string response, or a structure over the bound by itself).
**Why:** a JSON text cut mid-way no longer parses, and the Prompts tab
showed it as escaped JSON; a list inside the response would collide
with the tool's own keys (Glob's `truncated` flag).
**Rejected alternative:** cutting the serialised text; a `truncated`
key or a `"…"` element inside the response; proportional shares (they
shorten a short stderr when stdout is long).

## D275 -- Coding agents are connected by `flightdeck connect`, which the installers offer and never run unasked

**Date:** 2026-11-15
**Decision:** `flightdeck connect <agent>` connects a coding agent
(`claude-code`: the plugin from the flightdeckhq/flightdeck marketplace,
the server and token saved in its options), `--remove` undoes it, no
argument lists the agents, and `--detected` is the installers'
tab-separated query. Each agent is a connector in one registry: detect,
status, then a planned connect or disconnect. The installers ask per
agent found on a terminal, print the command otherwise, and follow
`FLIGHTDECK_CONNECT` (ids, `all`, `none`); a failed connect never fails
an install. A token reaches the agent's CLI on stdin, never on argv.
**Why:** every install channel ships the binary, not a script; new
agents become connectors without installer changes; changing another
tool's configuration is the user's call.
**Rejected alternative:** the installer installing the plugin silently
when `claude` is found; agent logic in install.sh and install.ps1 (two
copies per agent, none for brew or pip); a `--token` flag (seen in `ps`).

## D276 -- A LangGraph child session is a real sub-agent: a node of a hand-built graph, never an agent's own steps

**Date:** 2026-11-15
**Decision:** refines D126's LangGraph predicate. Each run of a node the
application registers on a graph it builds opens a child, whatever the
node's shape (a function, a Runnable, its own `ToolNode`), nested under
the child whose work it runs in. The nodes `create_agent` and
`create_react_agent` register (model, tools, middleware and model hooks)
open none, decided at `add_node` from the calling module; so do
compiled-graph and generator nodes. A graph run inside another and a Deep
Agents `task` call are real sub-agents too, to get a child from the graph
run itself (#185).
**Why:** the maintainer's rule, "real sub-agents only": an agent's model
and tool steps are that agent, not agents of their own.
**Rejected alternative:** one child per node everywhere (seven children
per three-step `create_agent` loop, nine flat ones for a one-task Deep
Agent, none named after the sub-agent, two extra posts per child).

## D277 -- `--port` picks the port on loopback, `--public` opens every interface, and a `--listen` port with no host is loopback

**Date:** 2026-11-15
**Decision:** `--port N` (`-p`, `FLIGHTDECK_PORT`, 1-65535) serves
`127.0.0.1:N`; `--public` (`FLIGHTDECK_PUBLIC`) serves `0.0.0.0` in its
mode and combines with `--port`; `--listen` with either is a usage error,
a flag overriding the other side's variables. `--listen :N` is
`127.0.0.1:N`, warned, and refused beside a supplied token. A bound
socket that disagrees with the mode stops the start.
**Why:** `:N` bound every interface, which silently left local mode
(development token refused, reachable from the network) for someone
who only wanted another port.
**Rejected alternative:** keeping `:N` on every interface with a
warning (the exposure still happens); a `--port` that changes the host
(port and reach are separate choices); renaming `FLIGHTDECK_PORT`, which
Kubernetes service links set to `tcp://…` (the services use the name
already; such a value is no port and reads as unset).

## D278 -- A LangGraph graph run started inside another opens one child, named for the run; a top-level run opens none

**Date:** 2026-11-15
**Decision:** `Pregel.stream` / `astream` are wrapped: a run whose own or
inherited config carries another run's task id, or that starts in a
child's scope, opens one child (role: `run_name`, the graph's name, the
enclosing node unless an agent's own step, else `subgraph`), its input
and final state the messages. Deep Agents `task` sub-agents, agents used
as tools and compiled-graph nodes come from this; no Deep Agents import.
A `RemoteGraph` opens none.
**Why:** one seam, and the task id LangGraph sets on every task, cover
every way a graph runs inside another.
**Rejected alternative:** wrapping Deep Agents' `task` tool (private
API; agents used as tools stay uncovered); `lc_agent_name` as the role
(every run under an agent inherits it); a child for the top-level run
too (a duplicate of the sensor's session).

## D279 -- An agent too old for `flightdeck connect` is found but outdated: checked by its own help, exit status 5

**Date:** 2026-11-15
**Decision:** extends D275. Before planning, a connector checks that the
agent's CLI has the commands and options it runs, from the CLI's own
help (for Claude Code, `plugin configure` with `--values-stdin`, and
`--json` on `plugin marketplace add`). One that lacks them is
`outdated` in `--detected` (`connected` if its plugin list shows the
integration on), `too old` in the listing, and a connect changes
nothing and exits 5 with what to do (`claude update`, or the `/plugin`
commands); the installers print that hint and ask nothing. A step
refused as an unknown command or option also exits 5.
**Why:** Claude Code 2.1.283 failed with `unknown option '--json'`, and
"run it again later" fails the same way until the agent is updated.
**Rejected alternative:** a minimum version number (wrong for builds
between releases and for every future agent); reusing exit 1 or 3.

## D280 -- A loopback instance records its address in `<data dir>/instance.json`, which `flightdeck connect` reads

**Date:** 2026-11-15
**Decision:** a loopback instance writes `{"listen", "pid"}` (0600, no
token) while it runs; `--public` and `--domain` write none. `connect`
with no `--server` reads it from the server's data dir, counting it only
for a loopback address whose process lives and whose health routes
answer: a new connection goes there, a loopback one where nothing
answers is re-pointed there. At start a loopback instance logs a line
per agent reporting to another loopback address.
**Why:** an agent connected to port 4000 kept posting there after the
server moved to 4100, and nothing said why no session arrived.
**Rejected alternative:** scanning loopback ports (slow, finds foreign
services); the address in `flightdeck.lock`, which outlives every stop
by design; offering a public instance (it refuses the development token).

## D281 -- A sensor proxy reports each call to the session active at that call, so a client outlives `teardown()`

**Date:** 2026-11-16
**Decision:** every call through an intercepted client (the patched
methods, the OpenAI class patch's proxies, `wrap()`'s) reads the session
when its request goes out (an async call when awaited; Anthropic's
`stream()` when called), with a provider for its capture setting; with
none (or the class unpatched) the SDK gets it untouched. An Anthropic
re-patch reinstalls the same methods, so bound views meter again.
**Why:** proxies kept the session of their first use: after `teardown()`
and `init()` a reused `ChatAnthropic` reported nothing, and an `OpenAI`
client or `ChatOpenAI` reported to the ended session, whose policy still
blocked calls made with the sensor torn down.
**Rejected alternative:** asking applications to rebuild clients after
`init()` (frameworks cache clients out of reach); walking live objects
to clear cached proxies (gc traversal, misses frameworks' references).

## D282 -- A Google ADK child session is a sub-agent run; the root agent and the workflow agents open none

**Date:** 2026-11-16
**Decision:** a sensor plugin, put first in every ADK runner, opens a child
per agent run reached by transfer, run by a workflow agent (one per loop
iteration; parallel branches at once) or used as a tool (`AgentTool`,
`include_plugins=False` too), nested under the nearest ancestor with an
open child, else the run's caller. The root agent of a top-level run is the
sensor's session; `SequentialAgent`, `ParallelAgent` and `LoopAgent` open
none. `transfer_to_agent` posts `agent_handoff` on the agent handing off.
The plugin reports no `tool_call` and reads no tokens.
**Why:** "real sub-agents only" (D276, D278); the calls stay on the
sensor's session, metered by the provider patches.
**Rejected alternative:** a child for the root agent, as the OpenAI Agents
wrap opens one (a duplicate of the sensor's session); children for the
workflow shells (no agent of their own); token counts from ADK's
`after_model` callback (a second count beside the provider patches).

## D283 -- The sensor reads a call's iterator arguments into lists for itself and hands the SDK an iterator of its own over the same items

**Date:** 2026-11-16
**Decision:** with a session active, the sensor reads each iterator in the
arguments it reads (`messages`, `system`, `tools`, `input`, `instructions`,
`prompt`; 64 levels deep) into a list; the SDK gets the sensor's iterator
over those items, which records each pass, and content stores what the last
pass yielded. One that raises still gets the policy check, then raises from
the SDK where it reads it. Other arguments reach the SDK untouched.
**Why:** the estimate (`count_tokens`, `token_counter`, tiktoken) exhausted
a generator `messages`, so the provider received an empty list.
**Rejected alternative:** handing the SDK the sensor's list (calls the SDK
rejects without the sensor would succeed); a generator (blind to the SDK's
second read: content held tools never sent); walking every argument (an
iterator only the SDK reads must not change the call).

## D284 -- A system prompt given as a list of content blocks is stored as that list, in a column of its own

**Date:** 2026-11-16
**Decision:** a content's `system` is text, a list or null, by the JSON
type sent. Text stays in `event_content.system_prompt`; a list goes to a
new nullable `system_blocks` (JSONB), at most one per row; any other type
is dropped alone, with a warning. The content endpoint returns either as
`system_prompt`. OpenTelemetry GenAI instructions go as their list (any
other value as its JSON text).
**Why:** an Anthropic call with `system` as blocks (prompt caching) lost
all its content: the worker's string field refused the array.
**Rejected alternative:** the list as JSON text in `system_prompt` (text
that reads as JSON would turn into blocks); flattening to one string
(loses `cache_control`); a `system JSONB` replacing the TEXT column
(rewrites every prompt); a second API field, or a rename to `system` (a
client that reads only `system_prompt` sees null for block-list calls).

## D285 -- A pydantic model in a call's arguments is stored as the SDK's request dump of it, worked out by the sensor

**Date:** 2026-11-16
**Decision:** the sensor reads a pydantic model in the arguments it reads
as `model_dump(mode="json", exclude_unset=True, exclude=__api_exclude__)`,
by alias for anthropic 2.x: the rule both SDKs apply to a model in a
request body. The parity tests compare it with the received request on
every lane. An object it cannot write that way leaves the event without
content; nothing is stored as a string.
**Why:** a tool-use loop passes the SDK's reply objects back, and their
content was dropped (or, for Responses input, dumped with unsent fields).
**Rejected alternative:** calling the SDKs' own transforms (`maybe_transform`,
`openapi_model_dump`: private, absent in some lane releases); recording
the request body at the HTTP client (a new patch on every SDK client,
blind to litellm's own transports); `str()` (not what was sent).

## D286 -- An Anthropic `messages.stream()` call reaches the SDK when made, and the stored copy is the one the sent request holds

**Date:** 2026-11-17
**Decision:** the sensor calls the SDK's `stream()` when the caller does,
after the estimate and the policy check, and enters the manager it
returns. With capture on it copies the arguments at the call and on
entry; when they differ, the request the stream answered picks: the
call's copy if it holds what was sent for every changed argument, else
the entry's. An argument holding no iterator reaches the SDK as the
caller's own object.
**Why:** anthropic 0.86 builds the request in `stream()`, 2.x on entry;
calling the SDK on entry sent, on 0.86, a change made in between.
**Rejected alternative:** reading the SDK's version to pick the moment
(silently wrong on the first release that moves it); storing the request
body read off the response (a second content source, for one path only).

## D287 -- Gemini is metered at google-genai's request methods, one event per billed request, its content the request body as sent

**Date:** 2026-11-17
**Decision:** the sensor patches `_generate_content`,
`_generate_content_stream` and `_embed_content` on `Models` /
`AsyncModels` (google-genai 1.64+): each automatic-function-calling round
and continuation hop is its own `post_call`. `provider=google`; platform
`gemini-api` or `vertex`. `tokens_output` = candidates + thoughts,
`tokens_reasoning` = thoughts. Content is what the provider received:
the method runs on a copy of its `Models` whose API client records the
request dict the SDK hands it (and a non-streamed response body), and
`contents`, `systemInstruction`'s parts and `tools` are stored from it,
in the body's spelling; a stream's response is its chunks by alias. Not
recorded: no content, never another shape.
**Why:** the public methods return only the last round's response;
reasoning is a subset of output for every provider. The SDK rewrites
the arguments into the body, with a spelling that varies by release and
platform: the caller's arguments would store whatever form the caller
wrote, and the viewer would need the SDK's normalisation.
**Rejected alternative:** patching the public methods (undercounts
multi-round calls); the httpx layer (blind to which call a request is);
the caller's arguments as content; re-running the SDK's private
converters (a second conversion, which a one-shot iterable cannot feed).

## D288 -- Text takes a text-safe shade of its hue; the hue tokens stay as they are

**Date:** 2026-11-18
**Decision:** where a hue token reads under WCAG AA (4.5:1) as text,
text takes a `-text` token instead (`--muted-text`, `--accent-text`,
`--event-llm-text`, `--event-tool-text`, `--danger-text`,
`--success-text`, `--warning-text`): the nearest shade of the same hue
that reaches 4.6:1 (AA with a margin for 8-bit compositing) on the
surfaces it is used on, or an alias of the hue where the hue already
does, so both themes define the same set. Badges
keep their hue's tint and border and take the `-text` token for their
text. The Prompts tab and the embeddings viewer use them; a unit test
measures every text there against themes.css.
**Why:** the hue tokens also colour badges' tints, charts, swimlanes
and borders across the app, where they are not text.
**Rejected alternative:** darkening or lightening the hue tokens
themselves (changes every chart, badge and swimlane at once); per-theme
colours chosen in components (components would branch on the theme).

## D289 -- An Anthropic stream helper is policed and reported when its manager is entered, once per entry

**Date:** 2026-11-18
**Decision:** supersedes D286's "after the estimate and the policy
check" and D281's "Anthropic's `stream()` when called". Each entry,
where the request goes out, finds the session active then, checks the
policy (BLOCK and the kill switch raise from the `with`; a DEGRADE has
the SDK rebuild that request) and emits the `pre_call`. A sync
re-entry is a second request; an async one is the SDK's `RuntimeError`.
**Why:** the SDK sends nothing before an entry and every request passes
one; an unentered manager left an orphan `pre_call`.
**Rejected alternative:** enforcing at `stream()` (weaker: a manager made
under budget could send later, a sync re-entry would skip the check);
checking at both moments (a WARN reported twice, one call refused twice).

## D290 -- Usage is asked for where the request is final, never at a layer whose decision the caller observes

**Date:** 2026-11-18
**Decision:** a litellm stream shows its caller exactly what litellm
shows; the sensor never changes litellm's `stream_options` nor hides or
rewrites a chunk. It asks on the body actually sent (`extra_body` merged
over the arguments key by key): at the SDK on litellm's provider request
only, removing what the ask causes before litellm reads it; in the body
on litellm's OpenAI-shaped handlers; elsewhere not at all. An explicit
`include_usage: false` is sent as `true`, its usage chunk removed before
the caller's layer reads it. Counts: the provider's, or the estimate on
a named list; never litellm's own.
**Why:** litellm decides what its caller sees, so hiding by the caller's
options hid chunks litellm shows and on 1.104 made `async for` raise.
**Rejected alternative:** asking through litellm's `stream_options` and
hiding what that adds by chunk shape; rewriting litellm's chunks.

## D291 -- An embeddings event too big to send gives up its vectors first, so its input arrives whole

**Date:** 2026-11-19
**Decision:** on an event over the 768 KiB body limit whose content holds
an embeddings call's vectors (`embedding_output`), the sensor replaces
them, all of them and base64 ones too, by the size rule's marker alone,
`… [flightdeck: kept 0 of N bytes to fit the event size limit]` (N: the
size of their JSON). Only then does the string cut apply, to the rest,
never to that marker. `event_content.embedding_output` then holds the
marker string in place of the vectors; vectors that fit are stored.
**Why:** vectors are numbers no string cut shortens: from about 24
texts at 1536 dimensions the event went without content, its input lost
and the call indistinguishable from one with capture off.
**Rejected alternative:** not capturing vectors at all (they are kept
whenever they fit); keeping the leading vectors that fit (a partial
matrix reads as the whole response and disagrees with
`output_dimensions`).

## D292 -- A badge's label takes a badge text token; the shared `-text` tokens are not darkened for it

**Date:** 2026-11-19
**Decision:** extends D288. An event-type badge and an MCP policy
decision pill draw their label in a `-badge-text` token of their hue's
family (`BadgeConfig.textVar`): the nearest shade that reads at 4.6:1
over the label's tint on every row the badge sits in, focused, hovered,
linked and active rows included, or an alias of the family's `-text`
token or of the hue where that already does. The hue stays the tint,
the border, the dot and the chart mark.
**Why:** on a tint in an accent-washed row no shared `-text` token
reaches the floor in the light theme, and those tokens set other text
(JSON keys and strings, tool names, role badges).
**Rejected alternative:** darkening the shared `-text` tokens (moves
every text that uses them); one shade per site (seven sites drawing one
badge would drift apart).

## D293 -- Flightdeck runs in the background as a per-user service the CLI writes for the system's own manager

**Date:** 2026-11-19
**Decision:** `flightdeck service install` writes a systemd user unit
(Linux) or a launchd agent (macOS) for the user who runs it, with the
running binary's path and the server flags baked in, and starts it; it
refuses root. A database URL reaches the unit only as a file path
(`--database-url-file`, a new server flag). The CLI writes the file,
never the server; one instance per data dir, Homebrew's service included.
**Why:** after a reboot the binary was down until started by hand and
the plugin dropped every session in between; the two managers ship with
the OS and need no privileges.
**Rejected alternative:** a system-wide unit or launchd daemon (root,
and another user's home, so another data dir); a service-manager
library or Windows-style service wrapper (a dependency for two text
files); leaving it to `brew services` and Docker (no flags, no Linux).

## D294 -- Backup and restore are commands of the binary, and a start that migrates SQLite keeps a copy first

**Date:** 2026-11-19
**Decision:** `flightdeck backup` writes a verified `VACUUM INTO` copy,
never over an existing file. `flightdeck restore` holds the server's
locks, stages and checks the copy beside the database, moves the old
database aside with its `-wal` and `-shm` (never deleted), and swaps by
rename under a marker the next start finishes or undoes. Before a start
migrates SQLite it keeps `backups/before-*` (the last two), skipped with
a warning when free disk is below twice the database's size.
**Why:** the documented procedure needed `sqlite3`, which Windows lacks,
and its traps (a stale `-wal`, an overwritten copy) lost data.
**Rejected alternative:** docs only; restore by byte copy (drops a
backup's `-wal`); refusing to start without room for the copy (drops
events); Postgres wrappers (`pg_dump` already does it).

## D295 -- A signal the handler defers is delivered to the main thread until it takes effect

**Date:** 2026-11-19
**Decision:** extends D239: once `session_end` is out, the drain thread
`pthread_kill`s the deferred signal to the main thread, then again every
100 ms while the handler that deferred it is still installed, up to the
shutdown's limit and slack (11 s from the signal).
**Why:** one delivery that lands as the main thread enters a blocking call
interrupts nothing; Python acts on it when the call returns (30 s in CI).
The next one interrupts the call, and PEP 475 runs the handler there.
**Rejected alternative:** the drain thread restoring the default action
and signalling the process (`signal.signal` works only on the main
thread; ctypes into `sigaction` bypasses Python's handler record);
`os.kill(getpid())` or `raise_signal` from the drain thread (the kernel
may pick another thread, `raise_signal` always does).

## D297 -- Under a litellm call, only litellm's own SDK request passes through; every other SDK call is policed and reported

**Date:** 2026-11-27
**Decision:** supersedes D191's mark covering the whole call. A mark says
what it owns (`OuterCall.owns`); a litellm call's owns only the OpenAI SDK
request litellm's own route code sends, told by the calling function, a
proxy's forwarding frames stepped over; the Anthropic override mark owns
Anthropic calls only. Any other SDK call is ordinary; a `CustomLLM` or a
wrapper function of its own between litellm and the SDK reports twice.
**Why:** such calls were reported by nobody and refused by no BLOCK, so a
litellm callback could spend past a block.
**Rejected alternative:** matching the client object litellm uses (callers
pass or cache clients litellm also uses); patching litellm's request
functions to set a flag (more private surface patched, the same names);
counting a custom provider's request as litellm's (its code is the user's,
and missing it hides a billed call; it is reported twice instead).

## D298 -- A litellm stream is handed back as an instance of litellm's own class, sharing the stream's attributes

**Date:** 2026-11-27
**Decision:** not a view with the stream's name and protocol but a
subclass of litellm's class, same name and module, whose instance shares the
stream's `__dict__`; iteration and `fetch_sync_stream` / `fetch_stream`
go through the guard, which sits in a slot.
**Why:** a litellm Router checks for `CustomStreamWrapper`, reads
`_hidden_params` and sends a lazy request itself: with the view
`Router.completion(stream=True)` raised `TypeError` on 1.104 and no
mid-stream fallback ran.
**Rejected alternative:** a proxy faking `__class__` (writes land on it,
litellm's methods run unguarded); assigning `__class__` on litellm's
object (the guard in its `__dict__` is a cycle, delaying a left-early
stream's report to the cyclic collector); patching `Router`.

## D299 -- The GenAI receiver maps a source only from a recording of its export; OpenInference and OpenLLMetry are not built until a user asks

**Date:** 2026-12-25
**Decision:** extends D246 and D256. The GenAI dialect maps four recorded
scopes (Pydantic AI, Strands, OpenAI Agents, Google ADK); Claude Code has
its own dialect. Spans and log records under any other scope, OpenInference's
and OpenLLMetry's included, are accepted and counted as rejected, naming the
scope. OpenLLMetry's OpenAI Agents package shares the mapped scope's name, so
its spans are read as that source without a recording of their own. A source
is added when a user asks for it, from a recording.
**Why:** the four exports already differ in what a span means and where the
version is, so an unrecorded mapping is a guess that could store wrong
tokens. Agno, Haystack and smolagents, the frameworks in view, are already
metered and enforced through their SDK calls; only structure is missing.
**Rejected alternative:** an OpenInference dialect for those three
(observe-only; #278 tracks them by demand); mapping any `gen_ai.*` span by
operation name (D246 rejected it).

## D300 -- The sensor's SDK floors stay low, and the Anthropic Middleware adapter is not built

**Date:** 2026-12-25
**Decision:** supersedes D175's floors and its `Middleware` clause; its
resource-layer patch stands, as D192 refined it. The extras stay at
`anthropic>=0.86` (D192) and `openai>=1.26` (D250). The guard on the SDK's
private layout is the canary `test_sdk_layout_the_patch_relies_on`, run on
the 0.86.0 floor and, in the SDK-majors lane, on the locked 2.x release.
**Why:** the resource patch already covers every client class from the
floor up, and a layout change fails a named test when the lock moves to
that release. The SDK takes middleware per client, when it is built, so an
adapter would still have to patch the client class to reach the user's.
**Rejected alternative:** `anthropic>=1` with a `Middleware` adapter. It
would rest on a public hook instead of private modules, but it drops users
on 0.x SDKs, or keeps both paths to maintain. Worth reopening when a
release breaks the layout in a way the patch cannot follow.

## D301 -- A client asks for its ancestors' directives, and a directive names its session

**Date:** 2026-12-25
**Decision:** an event may list up to 16 other sessions in
`directive_session_ids`; ingestion answers with the oldest directive pending
for any of them or its own session. The response names the addressee in
`directive.session_id`, and `features` says the server does this.
**Why:** when only a run's sub-agents make calls, a Stop on the root needs a
way to arrive. A directive is delivered once, and sensors up to 0.11 discard
the response to a child's start and end.
**Cost accepted:** a valid token can use up the directives of 16 sessions
with one event. It already could by posting as each; the take is logged at
info level, which the server prints by default.
**Rejected alternative:** falling back for every event with a parent (older
sensors would lose the kill switch); walking `sessions` in ingestion (the
rows may not exist yet); a heartbeat for the root after each child event (a
second request per event); a 400 for a `parent_session_id` equal to the
session (the 0.11 plugin sends it on a `Task` call and would lose the event;
it is read as absent).

## D302 -- A custom directive sent to a flavor leaves sub-agents out

**Date:** 2026-12-25
**Decision:** `POST /v1/directives` with `action=custom` and `flavor` reaches
the flavor's live sessions that have no `parent_session_id`, and answers 404
when only sub-agents are live. `shutdown_flavor`, `session_id` and `agent_id`
targets are unchanged.
**Why:** a sub-agent runs in its parent's process under the parent's flavor.
Sensors up to 0.11 discard a custom directive sent to one; once sub-agents
act on directives, one request would run the handler there once per live
sub-agent.
**Cost accepted:** a session another service reports as a sub-agent is left
out too, although it has a process of its own; it can be addressed by
`session_id` or `agent_id`.
**Rejected alternative:** keeping sub-agents in and having the sensor run the
handler once per process (the API would count and leave pending rows no
handler runs for); leaving them out of `shutdown_flavor` as well (a flavor
stop would miss a sub-agent whose parent has another flavor).

## D303 -- Every event of a turn says which one (`turn_id`), kept in the payload

**Date:** 2026-12-25
**Decision:** events gain an optional `turn_id`: 1 to 128 printable ASCII
characters, opaque, the same on a sub-agent's events as on its parent's. A
client sends its source's own id: Claude Code's prompt id, the trace id for
OpenTelemetry GenAI frameworks. `originating_event_id` is widened: a child's
`session_start` may name the event of the parent's run that started it. Both
live in `events.payload`.
**Why:** a run could not be split into prompts, nor a tool tied to its call. A
run is read whole through its existing index; 20,000 events take about 0.1 s,
so an index on the field would serve no query.
**Rejected alternative:** a column with an index (a write on every event and a
migration no query needs); deriving turns from time gaps (wrong as soon as two
requests overlap); backfilling old rows (they lack the ids); a new id recipe
for OTLP calls (a retry across the upgrade stores twice).

## D304 -- Every coding agent's session and event ids come from one recipe, and Go has one package for them

**Date:** 2026-12-25
**Decision:** a session of Codex, OpenCode, Gemini CLI, Copilot or Cursor is
`uuid5(NAMESPACE_FLIGHTDECK, "flightdeck://<agent>/session/<its own id>")`,
an event `.../event/<its own session id>/<what makes it unique>`. The
agent's own id goes in `context`. `contracts/identity_vectors.json` pins a
session, a sub-agent and an event of each. The receiver and the binary
derive them with `ingestion/identity`. Claude Code's ids do not change.
**Why:** hooks, telemetry and a plugin can report one session, and must
land on one row; the names cannot change once an id is stored.
**Rejected alternative:** Codex's thread id as the session id (a sensor or
SDK reporting the same thread would write to that row, and other agents'
ids are not UUIDs); `otlp/` in the name, as Claude Code's receiver has (a
hook's id would differ from the telemetry's); a copy of the Go package in
the root module (two derivations that can drift).

## D305 -- A catalogue refresh keeps the models litellm drops, marked retired

**Date:** 2026-12-25
**Decision:** extends D169 and D210. `make pricing-refresh` carries an entry
litellm no longer lists over from the previous catalogue with its last
rates, `retired: true` and a passed `deprecation_date`. A retired entry
prices a row only when no current entry does, and is no `degrade_to` target.
A listed model keeps its last fast-mode multiplier when litellm drops it.
**Why:** cost is computed when it is read, so dropping an id makes its
stored calls unpriced (the refresh of 2026-12-25 would have dropped 30), and
dropping a multiplier halves stored fast-mode calls (claude-opus-4-8). The
priority rate is not carried: one that vanished was an upstream error.
**Rejected alternative:** adding each dropped model to `pricing.yaml` by
hand, as D210 did for six. An operator's own file replaces it, so an install
with one would lose the prices, and every refresh would need the step
remembered.

## D306 -- An operator can turn OTLP content off for the whole server; an exporter's declaration can only ask

**Date:** 2026-12-25
**Decision:** supersedes D224's rejection of a server-side capture policy.
`FLIGHTDECK_OTLP_CONTENT=off` (`--otlp-content off`) makes ingestion drop
`flightdeck.capture_prompts` from every OTLP resource before a dialect
reads it, so nothing but metadata is staged or published; what was staged
or queued before the change is stripped too. The default, `declared`,
keeps the exporter's declaration as the only condition. The exporter is
told through `partial_success`.
**Why:** the declaration is not the operator's. A repository's settings
file can set it for Claude Code, and agents such as Codex send tool
arguments and output with no switch of their own.
**Rejected alternative:** a property of an access token (every token can
change every token, so it is no boundary); `off` as the default (it would
silently end capture for users who declare it); a check in each dialect
(the next one can forget it); the receiver alone (queued events would
still be stored with content for up to three days); one flag over the
sensor and the plugin too (their events carry content in many fields).

## D307 -- An OTLP exporter may declare attributes in a request header, and the header wins

**Date:** 2026-12-25
**Decision:** extends D224. `X-Flightdeck-Attributes` carries
`flightdeck.capture_prompts`, `.flavor`, `.billing_mode`, `.user` and
`host.name` for every resource in the request and replaces the resource's
values. `capture_prompts=false` wins from either side, a header that does
not parse turns capture off, and the server's content setting (D306)
wins over both.
**Why:** Codex could not set resource attributes before 0.180.0 and Gemini
CLI cannot at all, but both send configured headers. The hooks beside them
read the same values from the file `connect` wrote, so both halves of a
session name one agent.
**Rejected alternative:** requiring Codex 0.180.0 (two days old); the
query string (it ends up in access logs); the resource winning (Gemini CLI
always sends its own `host.name`, and another program's
`OTEL_RESOURCE_ATTRIBUTES` can set a flavor); reading the agent's own
content switch as the declaration (it is on by default); refusing a
request whose header does not parse (exporters drop refused records).

## D308 -- A heartbeat may ask for a run's sub-agents, and a sub-agent's budget stop then stops the run

**Date:** 2026-12-25
**Decision:** `POST /v1/heartbeat` takes `include_sub_agents`. The answer is
the oldest directive pending for the session or for any session below it that
is not closed, and names its addressee. A client that asks this way, as
Gemini CLI's hook will, applies the directive to the whole run.
**Why:** a sub-agent is a session with its own token total, and Gemini CLI's
hooks carry only the root's id, so the client can neither list the sub-agent
(`directive_session_ids`) nor hold it alone. Without this a budget would bind
only the main agent, while the sub-agents do most of the reading.
**Rejected alternative:** budgets for the main agent only (a runaway sub-agent
is the case a budget is for); adding sub-agents' tokens to the root's total
(changes what a budget means for every client); returning sub-agents'
directives on every request (a tree walk on the busiest path, for one client,
and older clients would act on a stop that is not theirs).

## D309 -- A Claude model id loses its context-window tag when canonicalised

**Date:** 2026-12-25
**Decision:** for an id containing `claude`, canonicalisation drops a
trailing `[<digits>k]` or `[<digits>m]` before every other rule and again
after them, since a routing suffix can follow it, in the worker and in the
API's twin: `claude-opus-5-5[1m]` and `claude-opus-5-5[1m]:beta` are stored
as `claude-opus-5-5`. `model_requested` keeps the id as sent.
**Why:** Claude Code's hooks carry the tag and its transcripts do not, so
one session alternated between two models and the model facets listed both.
**Rejected alternative:** stripping it in the plugin only (installed
plugins stay old until updated, and other clients can send such ids);
keeping it as a separate model (it is the same model, and any long-prompt
price follows the token count); dropping it from every vendor's ids (what
a bracket means there is unknown); rewriting rows already stored (a full
scan of events on both databases for a cosmetic gain).

## D310 -- A late call of an agent that exports after its own end counts by its date

**Date:** 2026-12-25
**Decision:** extends D212. For `codex` and `gemini_cli` sessions the
worker adds a call's tokens to a closed session when the call is dated at
or before the session's latest stored `session_end`. While that end is not
stored, the event is redelivered. An end the reaper wrote is not compared.
**Why:** both agents flush their telemetry after their session-end hook,
so the last call of nearly every run arrives late. D212 refused to compare
dates because two clocks differ; here both dates come from the user's
machine and the server's clock is never read.
**Rejected alternative:** `ended_at` for an end not stored yet (the
server's clock); a tolerance after the end (a call inside it is a resume
to ingestion and late to the worker); delaying the end in a detached
process (killed with the agent on Windows); re-opening the session (a
re-attach mark on every run); the rule for every client (old plugins send
calls again under new ids, which would count twice).

## D311 -- A plugin gate is one command for two shells, and lets the call through when it fails

**Date:** 2026-12-25
**Decision:** the enforcement gate's command in `hooks.json` is valid in
POSIX shells and in PowerShell, answers `{}` in PowerShell when
enforcement is off, and both `PreToolUse` handlers set
`onFailure: "continue"`.
**Why:** on Windows without Git Bash, Claude Code runs hooks in PowerShell.
The POSIX-only command was a syntax error there, and a failing
`PreToolUse` hook blocks the call on such a machine, so the plugin stopped
every built-in tool with enforcement off.
**Rejected alternative:** exec form, `command` plus `args` (skipped
silently before Claude Code 2.1.139, and starts Node on every tool call);
`"shell": "bash"` (fails where there is no bash); a plain `node` command
(about 0.2 s on every tool call with enforcement off).

## D312 -- The Claude Code plugin does nothing under another host

**Date:** 2026-12-25
**Decision:** a hook sends nothing and decides nothing when its environment
holds another `PLUGIN_ROOT` or `<NAME>_PLUGIN_ROOT` equal to
`CLAUDE_PLUGIN_ROOT`, or when its payload carries `cursor_version` or a
top-level `hookEventName`. Cursor is answered `{}`.
**Why:** Codex, Copilot CLI, Grok Build and Factory Droid load Claude-format
plugins, Grok Build straight from Claude Code's own list of installed
plugins. Their runs would be stored as subscription Claude Code sessions
with no tokens.
**Rejected alternative:** reporting the host's own `client_type` from this
plugin (its transcripts and payloads differ, so tokens and billing would be
wrong); a fixed list of host names (the next host is missed until a
release); requiring a Claude Code variable instead (a version that lacks it
would go silent).

## D313 -- A block by the MCP failsafe carries policy_id=local

**Date:** 2026-12-25
**Decision:** when `mcp_block_on_uncertainty` blocks a call because no
policy could be fetched, the `policy_mcp_block` event carries
`policy_id="local"` and `scope="local_failsafe"`. Ingestion keeps
refusing a policy event with an empty `policy_id`.
**Why:** the event was sent with an empty id and answered 400, so the one
block an operator most needs to see never landed. `local` is the value the
sensor's own token threshold already uses.
**Rejected alternative:** accepting an empty id at ingestion. The check
catches a client that forgot the policy, and every reader would then need a
meaning for "no id".

## D314 -- A Gemini interaction is one call per request, and an agent's id is its model

**Date:** 2026-12-25
**Decision:** the sensor patches the generated `Interactions.create` /
`AsyncInteractions.create` of google-genai 2.9+. Each request of an answer
the SDK continues is a call. The caller always gets the SDK's own stream
or response object. An `agent=` run reports the agent id as its model,
also under a degrade, which cannot apply to it. Input is the reported
total less output and thoughts.
**Why:** the public method merges the requests Google bills one by one; the
catalogue prices the Deep Research agents by id; a Deep Research answer
names no tool-use count, only a total that includes it (57% of the tokens
in Google's own example). A live URL context call confirmed the sum.
**Rejected alternative:** the public `create` (hides requests); a stream
object of the sensor's (the SDK reads `stream.generator` and would bypass
it); adding up the named token fields (loses that 57%); refusing an agent
under a degrade (the policy asks for a cheaper model, not a refusal); a
child session per managed agent (Google runs it, and it is one request
here).

## D315 -- A Gemini background run is counted when its result is read

**Date:** 2026-12-25
**Decision:** extends D314. A background `create` posts its `pre_call`;
its `post_call` comes from the first `get`, or a `cancel` with usage, that
returns the run finished, else from the session's end (or a 257th pending
run) on the pre-call estimate. `latency_ms` is the run's `updated` less the
`created` its `create` answered with, and null when that is not believable.
**Why:** `create` returns before there is any usage, and Deep Research runs,
which must be background runs, are the dearest calls there are. Live, a
finished answer's `created` equals its `updated`, and a cancelled run has
no usage, or one of zeros.
**Rejected alternative:** reporting at `create` on the estimate; polling
from the sensor (no background work of its own); the time until the result
was read as latency (it measures the application's polling, and a deferred
run can queue for a day).

## D316 -- One written algorithm computes every MCP server identity, and a URL it cannot read is not guessed at

**Date:** 2026-12-25
**Decision:** extends D127 and D196. Identity follows one algorithm, held by
`contracts/mcp_identity_vectors.json`, not each language's URL parser. A URL
that common parsers read differently matches no entry and takes the
strictest decision the policy holds; the API refuses to save one. The API
stores `${NAME}` references as typed and never expands them; what leaves a
process shows them unexpanded. A server known only by name is
`named://<authority>/<name>`. The clients and the preview also read the
spellings that 0.11 stored, in entries only: an IPv6 address without brackets
stands for each reading it has, a Unicode host for its plain Punycode. On a
write, an entry with the exact text of one the policy holds is kept unread,
or two old spellings would lock each other. A URL whose shown form, its
references expanded, is not the URL connected to counts as unreadable;
showing the expanded host would send a variable's value.
**Why:** the three parsers disagreed on encoded, non-ASCII and IPv6 URLs, so
a deny entry could match no client. For
`https://evil.example\@allowed.example/mcp` Node connects to one host and
httpx to the other, so either reading is a bypass somewhere. D127 rejected
identity by name because an impostor inherits the decision; that stands
wherever a URL is known.
**Rejected alternative:** the WHATWG rules in all three languages (wrong for
the Python clients, and they need an IDNA table the sensor does not ship);
rewriting stored entries in a migration (older clients would stop matching
them); matching a command as an exact argument list (invalidates every
stored command, for a difference only an argument with a space can show).

## D317 -- The API works out a run's turns on every read; the browser does not

**Date:** 2026-12-25
**Decision:** the query API arranges a run into turns, newest first, each
with its calls, tools, sub-agent runs, latency, typed tokens and cost, priced
by the expression every other cost uses. A sub-agent is counted per turn:
each turn gets what the sub-agent spent in it. The answer holds ids, names
and figures, never content, tool input or error text.
**Why:** the run drawer holds at most 100 events of a run, so it would cut
turns anywhere; it has no prices; and it would need a request per sub-agent.
**Rejected alternative:** a cost field on every event of the list endpoints
(prices every row of every page for one view); storing the tree (a second
copy to keep in step with late and replayed events, while prices change); a
sub-agent's whole total on the turn that started it (a later prompt's spend
lands on an earlier one); a view built from OpenTelemetry spans (covers one
source).

## D318 -- An element of `context.mcp_servers` may be the server's name alone

**Date:** 2026-12-25
**Decision:** a string in `context.mcp_servers` counts as that server's
name wherever an object with a `name` does. Any other JSON there is
accepted, stored as sent and names no server. The API's and the worker's
SQL looks at an element's type before it reads a key of it.
**Why:** the released Claude Agent SDK interceptor sends names. On SQLite
one such session made `GET /v1/sessions` answer 500 for every session; on
Postgres its servers were missing.
**Rejected alternative:** refusing the shape at ingestion (a 400 loses the
`session_start` of every installed sensor that sends it); rewriting names
into objects in the worker (rows stored before it would still fail the
list, and the stored context would no longer be what the client sent);
fixing the sensor only (installed sensors keep sending names).

## D319 -- Ingestion refuses an event the worker cannot decode, by running the worker's decode

**Date:** 2026-12-25
**Decision:** ingestion declares the event with the worker's Go types and
decodes every event and heartbeat body into it. A value that does not
decode is a 400 naming the field, on every event type.
**Why:** a wrong JSON type in most optional fields was answered 200, and the
worker then dropped the whole event. Go's decoder has rules a hand-written
type table misses: `5.0` is no integer, a number can overflow, a repeated
or case-folded key is decoded too.
**Rejected alternative:** a check per field (each new field starts
unchecked); converting the value, `5.0` to `5` (a client's defect would
stay hidden, and `POST /v1/events` publishes what was sent); a worker that
skips the bad field (the event is stored with a hole and its sender is never
told); one struct in a module both services import (the worker's struct
would leave its package for the sake of one check; a test that reads its
source pins the copy).

## D320 -- An OpenCode session is one Flightdeck session for its whole life

**Date:** 2026-12-25
**Decision:** the session id is derived from OpenCode's. The session ends
when it is archived or deleted and whenever OpenCode closes the plugin, for
whatever reason, and the next activity sends a `session_start` that re-opens
it.
**Why:** OpenCode keeps conversations for days on a background server, so
there is no invocation to key on, and tokens sent to a closed session do not
count.
**Rejected alternative:** a new Flightdeck session per run (one conversation
becomes dozens of rows); never sending an end (every session, `opencode run`
included, stays lost until the reaper closes it); working out why the plugin
is closed, to keep sessions open over a reload (OpenCode's shutdown event
reaches the wrong instance or comes too late).

## D321 -- A tool's outcome in an Agent SDK run comes from the stream, its time and that it ran from hook callbacks

**Date:** 2026-12-25
**Decision:** extends D221 and D222. The result and whether it is an error
are read from the message stream; `PostToolUse` and `PostToolUseFailure`
callbacks give the time and confirm a failure; MCP calls are sent as
`mcp_tool_call`. A call is a refusal, with a `permission_denied` signal
and no `error`, only on positive evidence. `max_buffer_size` is raised
when unset, and the callbacks are left out when the application set it or
passed a custom transport.
**Why:** the stream has a result for every call, refused ones included;
only the callbacks say how long it ran. A tool's output on the callback's
line can pass the SDK's line limit, which ends the application's run.
**Rejected alternative:** callbacks alone (they miss refused and rejected
calls); the stream alone (a time measured there includes permission
prompts, and a failure looks like a refusal); overriding a limit the
application set, or registering the callbacks on a transport whose limit
cannot be raised; reading a missing failure callback as a refusal (a late
one would hide a failure); counting refusals as errors.

## D322 -- An Agent SDK run's tokens are settled against its results, and calls the stream hides are one unlisted call per model

**Date:** 2026-12-25
**Decision:** extends D221. A call's output is estimated and marked
(`provider_metadata.output_tokens_source`), the turn's last call takes what
the result leaves, capped by its model's total, and what `model_usage`
states beyond that is one `post_call` per model with `query_source=unlisted`.
**Why:** an assistant message's output count is a placeholder, and
sub-agents' text replies, compaction and titles never reach the stream, so
runs, their cost and token budgets were undercounted.
**Rejected alternative:** turning on partial messages (100 unread ones stop
the SDK from answering hooks); reading the transcript (not in step with the
stream, or absent); Claude Code's own telemetry (takes over the
application's settings); holding calls until the result (no live view);
remembering totals between runs (counts another worker's spend twice).

## D323 -- An Agent SDK turn's reported cost is kept on `turn_ended` and never enters the estimated cost

**Date:** 2026-12-25
**Decision:** extends D219. An Agent SDK turn's result is a `turn_ended` signal. On
a metered run it carries the turn's share of `total_cost_usd` as
`cost_reported` with `cost_source=agent`. No `post_call` of such a run
carries a reported cost, and a subscription or local run sends none.
**Why:** the figure is per turn and is Claude Code's own list-price
estimate, not a bill. Exact running totals at each turn make it useful to
compare with Flightdeck's estimate, which adds up across agents.
**Rejected alternative:** splitting it over the turn's calls (invents
per-call figures); using it as the cost of single-call turns only (one run
priced from two tables); showing it on a subscription (nothing is billed at
it).

## D324 -- A connector may write files of its own, edit the agent's settings, and compare a version when nothing else tells

**Date:** 2026-12-25
**Decision:** extends D275 and D279. A connector whose agent has no command
that installs an integration writes files: its own in the data dir's
`agents` folder, and the agent's settings, keeping comments and every
other key. What it replaces is saved and restored. It compares a version
only when no help text shows the need and the agent's documentation names
the version. Its status and its removal read files and work after the agent
was uninstalled.
**Why:** only Claude Code has a command that installs an integration. A
connector that could not remove without its agent would leave a saved token
in the settings of a program that is gone.
**Rejected alternative:** printing instructions for the user to follow; a
minimum version for every agent (D279's reasons); removing through the
agent's own command only (`flightdeck uninstall` would stop at an agent
that is gone).

## D325 -- What `flightdeck connect` saved decides; a variable can only make a run report or enforce less

**Date:** 2026-12-25
**Decision:** hooks and plugins of the coding agents other than Claude Code
take the server, the token, the user, the host, capture and stops from one
file per agent in the built-in data dir. Connect reads the environment
once. During a run a variable can turn content or stops off, nothing else.
**Why:** `FLIGHTDECK_SERVER` and `FLIGHTDECK_CAPTURE_PROMPTS=true` are
exported for the Python sensor. Followed by a hook, they would send a
developer's own chats to the company's server, or content that was turned
off. An agent's own telemetry cannot follow a variable, so half a run would
go elsewhere.
**Rejected alternative:** the Claude Code plugin's rule, where variables win
(it predates connect and has no other place for some settings); the data
dir from `FLIGHTDECK_DATA_DIR` (the server, the shell and the desktop that
starts the agent often differ).

## D326 -- A coding agent is read from its own record, and Flightdeck's hooks add structure and control

**Date:** 2026-12-25
**Decision:** numbers and content come from what the agent itself writes:
its OpenTelemetry logs (Codex, Gemini CLI), its session log (Copilot), its
hooks' payloads (Cursor), or a plugin in its process (OpenCode). Each fact
has one source. Hooks of agents other than Claude Code are a subcommand of
the binary, `flightdeck agent-hook`, which always exits 0 behind a command
string that turns any failure into "no decision". A hook the agent waits
for sends its own event first and gives events kept from an outage at most
100 ms; one that can only report sends the kept ones first. Supersedes D179: the
order is Codex, OpenCode, Gemini CLI, Copilot, Cursor, and Cursor needs no
Admin API for tokens.
**Why:** telemetry needs no approval and no code in the agent. The binary
is on every machine that ran connect; Node is not. With 60 kept events and
a server that answered in 60 ms, a tool call waited over two seconds.
**Rejected alternative:** hook packages on the JavaScript core for every
agent (needs Node; a second copy of what telemetry says); one event from
two sources, merged on the server (counted twice whenever the merge
misses); a plain command string (the previous release answers it with exit
2, on which Codex blocked every prompt and repeated model calls without
end).

## D327 -- An uncompressed OTLP body may be 16 MiB, and two large ones are read at a time

**Date:** 2026-12-25
**Decision:** an uncompressed OTLP body may be 16 MiB instead of 4. A gzip
body stays at 4 MiB as sent and 16 inflated. Reading past the first 4 MiB
takes one of two places, waited for at most 2 seconds, then 503 with
`Retry-After`. Proxies in front must let 16 MiB through on `/ingest/`.
**Why:** Gemini CLI can neither compress nor split an export and repeats
the conversation in every model call, so one image cost a session its
token counts. Two places bound the extra memory at 32 MiB.
**Rejected alternative:** 16 MiB for every body without places (memory
grows with the connections); a decode slot taken before reading (slow
uploads would hold all three and stop every export); a place taken from
the `Content-Length` (a client that declares 16 MiB and sends nothing
would hold it); 16 MiB for gzip as sent (it may inflate to 16 MiB,
and OTLP compresses several times over).

## D328 -- Claude Code is recognised over OTLP by its instrumentation scope

**Date:** 2026-12-25
**Decision:** a resource with a scope under `com.anthropic.claude_code` is
Claude Code's whatever its `service.name`, except `cowork`. A
`service.name` the user chose becomes the flavor, below
`flightdeck.flavor`. The Claude Code version is the scope's.
**Why:** Claude Desktop reports its Code tab as `claude-code-desktop` with
the Desktop app's version, and Anthropic's Agent SDK guide tells users to
rename the service. Every such session was refused.
**Rejected alternative:** a list of known service names (the next rename
drops sessions again, and a user's own name can never be on it); keeping
`service.name=claude-code` as a second way in (a framework's spans sent
from a shell that exports that name would be refused, though their scope
says whose they are).

## D329 -- A Claude Code reply that was cut short stays a post_call; its start-up checks are not calls

**Date:** 2026-12-25
**Decision:** over OTLP, `request_status` maps to
`streaming.final_outcome=aborted` with `client_aborted` or
`error_mid_stream`, on the `post_call`. An `api_request` or `api_error` of
`model_validation`, `quota_check` or `verify_api_key` is counted as
rejected. An `api_error` is `terminal` only for the session's own
conversation.
**Why:** the record carries the cache split and Claude Code's cost, which
an `llm_error` cannot, and a failure Claude Code gives up on arrives as an
`api_error` of its own. The checks are a few tokens on a model the user
did not choose, once per start.
**Rejected alternative:** an `llm_error` with partial tokens, as the sensor
sends (prices cache reads as input and counts the failure twice); mapping
the checks (a session per start, with a wrong model on it); `terminal` on
every `api_error` (a failed background request would mark the session).

## D330 -- The Fleet's context facets are the nine runtime-context keys, fifty values each

**Date:** 2026-12-25
**Decision:** supersedes the "every key" part of D097; sessions of every
state still count. `context_facets` on `GET /v1/fleet` holds `os`, `arch`,
`hostname`, `user`, `git_branch`, `git_repo`, `orchestration`,
`python_version` and `process_name`, the keys `/events` filters by, the 50
highest counts of each. `frameworks`, which D097 gives as an example, goes
too: Analytics answers it (`sessions` by `framework`), and no page showed
it here.
**Why:** a context also holds a process id, a commit and a client's session
id, so the answer grew with every run ever recorded, and the count took
more than half of the Fleet request at 1,000,000 events. The dashboard
shows five of the nine.
**Rejected alternative:** a cache in the API (a slow first load, old
counts, the same size); counting recent runs only (the panel is about
composition, not live agents).

## D331 -- Estimated cost finds a price once per model and platform, inside the query

**Date:** 2026-12-25
**Decision:** extends D211. The formula is still summed per event at query
time, but the price row is resolved once per model and platform: on
Postgres by a cached lateral lookup whose only inputs are the two, on
SQLite by a short list joined to the events. Unpriced models and billing
modes come from the same rows. A request's statements run one after another.
**Why:** at 1,000,000 events a 90-day chart took 2.4 to 3.4 s. The
failed-stream filter had put the token count into Postgres' cache key, so
half the lookups missed.
**Rejected alternative:** a price key stored per event (a column, and a
backfill on every alias or override change, to save about 150 ms); a daily
rollup (nine dimensions, the filters and repricing need a key close to one
row per run and model); a cost stored per event (prices freeze, see D208);
a request's statements side by side (faster for one chart, slower for the
Analytics page on SQLite, 3.3-3.9 s against 2.3-3.4 s).

## D332 -- A page asks for its rows' data once, never once per row

**Date:** 2026-12-25
**Decision:** the run rows of `/v1/fleet` and `/v1/sessions` carry
`attachments` (the newest 100), and the swimlane draws from them, the
window's events and the live stream. They carry `end_reason`, that of the
run's newest `session_end`, the same way: one statement per listing.
`GET /v1/agents/summaries` answers for up to 100 named agents. The Fleet
loads its window's events, and nothing else, once more when the live
stream first opens, for the events stored between the load and the open.
**Why:** the Fleet sent about 320 requests per load and the Agents page
61. The Fleet's went to runs with nothing in view, and the runs in view
got no attachment times, so a re-attached start was not marked.
**Rejected alternative:** a cap on the per-run fetch (as many requests); a
batched events endpoint (the window load has those events); summaries
inside `/v1/fleet` (every Fleet load pays for them); a full resync on the
first open (it sends the roster, the run list and the directives twice).

## D333 -- A background request of Claude Code never replaces its session's model

**Date:** 2026-12-25
**Decision:** an event whose `provider_metadata.query_source` is outside its
session's conversation (not `sdk` or `repl_main_thread*` in a root session,
not `agent:*` in a sub-agent's) fills an empty `sessions.model` and never
replaces one. Every other event that names a model still replaces it. The
rule is the worker's, so it covers the plugin's `compact` call too.
**Why:** since 2.1.349 Claude Code also reports its background requests,
often on a small model, and one of them can be the session's last.
**Rejected alternative:** never taking a model from such a request (a
session would have none if Claude Code renamed its conversation's
requests); a list of background sources (Anthropic does not publish one);
leaving the model off the event (its tokens are priced by it).

## D334 -- A committed Claude Code recording holds structure and usage, not the text of a session

**Date:** 2026-12-25
**Decision:** a recording under `plugin/tests/fixtures/` keeps the fields the
plugin reads, the prompts the recorder sends, the texts its tests assert on
and the starts of text the plugin matches. A placeholder with a length stands
for every other text. The recorder writes only this form, and a test refuses
any other. Recordings of other agents and of telemetry are not covered.
**Why:** a transcript carries far more than the plugin reads: Claude Code's
own instructions, the model's prose, tool output. One held an account id
inside a thinking signature, where no search of the text finds it. The
plugin's events from the reduced recordings differ only in the text.
**Rejected alternative:** whole transcripts with known identifiers scrubbed
(a list of what to remove misses what the next version adds); transcripts
written by hand (they show what we expect, not what Claude Code writes);
rewriting published history to drop the earlier files.

## D335 -- GitHub Copilot's session logs are committed under the same rule as Claude Code's

**Date:** 2026-12-25
**Decision:** D334 holds for `tests/fixtures/agents/copilot-*` too, logs and
hook payloads alike. `tests/agents/copilot_contract.py` lists the record
types, fields and texts that stay. A record no reader needs keeps only its
place in the log, and a type nobody listed stops the recording.
**Why:** the log is what a connected Copilot is read from, so its reader needs
real ones to be tested with, in CI too. A raw log holds Copilot's system
prompt, the model's prose and opaque reasoning that can name an account.
**Rejected alternative:** logs kept outside git (no test in CI); leaving out
the records nobody reads (a reader must pass over them, and the counts a
manifest states would not add up); one list for both agents (their records
share neither names nor shape).

## D336 -- Flightdeck's own Postgres settings are set after connecting, not at startup

**Date:** 2026-12-25
**Decision:** every Postgres connection runs `set_config` for `jit` and
`lock_timeout` right after it is up; the `storage` module takes both out
of the startup packet. Parameters the operator put in the URL stay there.
**Why:** PgBouncer refuses a connection whose startup packet holds a
parameter it does not track, so with its default settings Flightdeck could
not connect through one, while the guide and the chart suggest a pooler.
**Rejected alternative:** documenting `ignore_startup_parameters` alone: the
pooler then drops both settings without a word, so the workers wait on a row
lock past their own deadline and Postgres compiles every analytics query.
Moving every URL parameter after the connection was rejected too: `options`
cannot be set that way, and some settings are accepted only at startup.

## D337 -- Capture off wins over the plugin's tool-input knob

**Date:** 2026-12-25
**Decision:** `captureToolInputs` only narrows a run whose capture is on.
When the run's stored capture is off, the worker drops the tool input a
`permission_requested`, `permission_denied` or `skill_command_requested`
signal carries, as it does a `tool_call`'s, and keeps a fixed list of
metadata keys. This supersedes the two-knob amendment of D103, which
allowed tool inputs with `capturePrompts=false`.
The Claude Code plugin counts its tool-input knob as off while prompts are
not captured, so the input does not reach the message bus's file either; the
worker's drop stays for older installed versions and other clients.
**Why:** capture off means that no prompt and no tool input or output is
stored. A command line can hold a secret as a prompt can, and one setting
that settles it can be checked on the server for every client.
**Rejected alternative:** two independent knobs (the tool inputs of a run
with capture off were already dropped everywhere but here); withholding
the fields in the plugin alone (installed versions, and other clients,
would still send them); a list of input keys to remove (a key a newer
client adds would be stored until the list caught up).

## D338 -- An event records whether it holds content, and nothing is removed for its age yet

**Date:** 2026-12-25
**Decision:** nothing removes stored data for its age yet, and there is no
setting for it. In place is what a removal goes by: `events.holds_content`,
set by the worker, says which rows to look at, and `retention_state` holds
a date before which nothing may go, seven days ahead on a database that
holds events. The date runs from the migration that stores it, so the
release that adds the removal must set it again in a migration of its own.
The removal is to take captured content 30 days after its event, inline
copies in the payload included, with a marker on the event, and a session
365 days after the last sign of life in its sub-agent tree; both windows
can be set, and 0 keeps everything.
**Why:** content is most of the bytes and the sensitive part; metadata
keeps a year of cost analytics.
**Rejected alternative:** content per finished session (an agent that runs
for months would keep its content for ever); keeping everything by
default, or a size cap (deletes unpredictably); deleting single events of
a kept session (its totals would no longer add up); an index condition
that lists the JSON fields (each new field needs a migration, and rows of
runs with capture off never leave the index); a few minutes of notice
after each start (nobody reads a service's log).

## D339 -- The sensor can record a sub-agent's calls on its child session, and no framework wrap asks for it yet

**Date:** 2026-12-25
**Decision:** supersedes the "calls stay on the sensor's session" part of
D259 (CrewAI, LangGraph, OpenAI Agents) and D282 (Google ADK), wrap by wrap
as each asks for it; no wrap asks yet, so every wrap's calls are still on
the sensor's session. In a wrap that asks, an event follows the child's
scope, pinned when the call is made; once the child has ended, it goes on
the nearest open ancestor. A Stop covers the session it names and what runs inside it, and
raises `DirectiveError` there. A child takes calls only on a server whose
responses list `child_directives`.
**Why:** per-agent tokens, cost and control are what child sessions are
for, and the server can now deliver a parent's directive on a child's event.
**Rejected alternative:** a made-up result so the run goes on (a crew would
publish work an agent never did); a `Session` object per child (two queues
and policy caches in one process); the call on both sessions (every total
counts it twice); an option to keep the old attribution (two shapes of data).

## D340 -- The default price overrides are in the binary, and an operator's file replaces them whole

**Date:** 2026-12-25
**Decision:** supersedes D210's fallback to the catalogue alone and D102's
place for the file. The default `pricing.yaml` is embedded beside the
litellm catalogue (`api/internal/store/pricing.yaml`). An operator's file,
found where it always was, replaces it as a whole. One that cannot be used
is ignored, and the default file applies as if there were none.
**Why:** only the Docker image packed the file, so every other install left
six retired Claude models unpriced, and each new way of installing could
forget it again. Whole replacement is what a file at
`/etc/flightdeck/pricing.yaml` in the image already meant.
**Rejected alternative:** packing the file into the archives, the formula
and the wheels (four places to keep right, and `go build` has none); laying
the operator's file over the default one (an entry could then not be removed,
and an alias could clash with an entry the operator never wrote); a copy at
the repository root (two files that must agree).

## D341 -- A reported cost is rounded to eight decimal places by the worker, on both databases

**Date:** 2026-12-25
**Decision:** the worker rounds `cost_reported` to the eight places
Postgres' `NUMERIC(14, 8)` keeps before it inserts the event, half away
from zero on the number's shortest decimal form. A cost the column cannot
hold is dropped with its source and the event is stored without it.
**Why:** SQLite has no scale and stored the number whole, so the API
returned a different cost for one event on each database. Ingestion
refuses a cost that large; should one arrive, the call's tokens are worth
more than a figure nobody can use.
**Rejected alternative:** an unscaled Postgres column (a schema change to
keep digits below a millionth of a cent; stored costs are already
rounded); rounding when the API reads (every query that sums costs would
have to do the same); `math.Round(v * 1e8) / 1e8` (inexact: some halves
go the other way than in Postgres); refusing the event (Postgres did, and
the call was lost after its redeliveries).

## D342 -- A stop is acknowledged at once, and the session's end follows its last call

**Date:** 2026-12-25
**Decision:** for the coding agents other than Claude Code,
`directive_result` goes out when the stop is learned. `session_end` waits
for the last call that can still be reported, except where the agent's
calls are counted by date (D310). After the end nothing is sent until
the agent's own start, or until stops are turned off in an agent whose
conversations have no end.
**Why:** the worker leaves out a call published after the end, and those
calls are paid for. A refused prompt or tool causes one more event, which
must not reopen the run.
**Rejected alternative:** ending at once, as the Claude Code plugin does
(its hooks can end the turn); counting calls after the end (every late
duplicate would count).

## D343 -- An interrupted sub-agent's end is owed first and marked second, and a sub-agent's end has an id of its own

**Date:** 2026-12-26
**Decision:** a Claude Code hook that finds an interrupted sub-agent
records its `session_end` as owed, under the lock of the session's owed
ends and in its process's name, and only then leaves the ended marker. A
sub-agent's `session_end` carries an event id derived from the child
session and the end's time.
**Why:** an end nobody sends is worse than one sent twice: the run stays
open until the reaper closes it, while the worker drops a second event of
one id. With this order every point at which a hook can be killed leaves
either no trace, so the next hook starts again, or an owed end, which the
next hook takes over from a dead process.
**Rejected alternative:** creating the marker with the `wx` flag as the
claim, its creator alone owing the end (a hook killed between the two
steps left a marker that kept every later hook away, and no end); letting
both hooks send and relying on the id alone (the end would no longer follow
the calls the other hook is still sending).

## D344 -- A variable that holds an MCP server's whole address, or its scheme and host, leaves the server without one

**Date:** 2026-12-26
**Decision:** the OpenCode plugin takes the values of variables out of a
server's address before the URL is read, and sends the shown form of what is
left (ARCHITECTURE, "Plugin (OpenCode)", MCP servers). When one value covers
the beginning of the host and what stands before it, the server is sent with
its name and transport and no `server_url`. A value in the host is taken out
when its variable is named like a secret, and shown otherwise.
**Why:** OpenCode gives a plugin the address with `{env:NAME}` filled in, and
hook addresses carry their secret in the path. A `${NAME}` typed in the same
place gives no URL by the identity algorithm, so both spellings are sent alike.
**Rejected alternative:** sending the scheme and host of such an address: the
two spellings would then be sent differently, and the host can be the secret.
Looking for the values after the URL was read: its escapes are rewritten and
its query is cut off by then, and a value with an escape or a `?` was sent.

## D345 -- One rule says what the texts of every coding agent's recording may be

**Date:** 2026-12-26
**Decision:** a committed recording of a coding agent, transcript, log, hook
payload or telemetry alike, holds structure, usage and our own texts. The
agent's system prompt, what its tools and their parameters are for and a real
model's prose are placeholders with a kind and a length. Recorders reduce
before they write, and one test covers every tree. This replaces D334's
last sentence, which left telemetry and other agents out.
**Why:** with a rule per agent, the recordings of OpenCode, Codex, Gemini CLI
and Claude Code's telemetry held what the transcripts and Copilot's had
dropped. No mapping reads it: reducing 65 scenarios changed only texts in the
events made of them, and nothing with capture off.
**Rejected alternative:** a list of what to remove (it misses what the next
version adds); keeping prompts that are public anyway (a rule with exceptions
needs a judgement for each recording); recording everything again (it costs
model calls and changes ids and counts that tests rely on); reducing the
frameworks too (their prompts, tools and programs are ours).

## D346 -- Cursor's test payloads are written by hand from public pages until a person records their own

**Date:** 2026-12-26
**Decision:** no Cursor runs here or in CI. Its fixtures are written by hand
from the documentation of its hooks and, for what that leaves out, from other
public pages. Each manifest names its pages with the date they were read and
says that nothing ran. The recorder a person can run beside their own Cursor
writes only the reduced form D334 and D335 ask for, from one list that a
test also holds the committed payloads to.
**Why:** there is no account to run Cursor with. A page can be opened and
checked by anybody; it shows what Cursor says it sends, not what it sends, so
nothing tested only this way is called supported.
**Rejected alternative:** committing the payloads other projects recorded
(another person's session, and a copy ages without anybody noticing); writing
from the vendor's program code (a reader of the fixture cannot check it); a
recorder that keeps whole payloads and cleans them later (the raw text would
be on disk, and a cleaner misses what it does not know).

## D347 -- The live stream opens only once the server hears the changes it carries

**Date:** 2026-12-28
**Decision:** `GET /v1/stream` registers the client with the hub before it
answers the WebSocket upgrade, and registration waits until the hub is
subscribed to the fleet changes. After 10 seconds without a subscription the
answer is 503, which the dashboard retries with its backoff.
**Why:** the bus delivers a change only to the subscriptions it has when it is
published, and the binary serves HTTP while its services start. A client let in
earlier saw the stream open, loaded what it shows, and missed what was stored
before the hub listened, with nothing to tell it so. The same holds for a
subscription that is lost: the hub closes its streams with code 1012, so that
each client reconnects, waits for the next subscription and loads again.
**Rejected alternative:** a "load again" message when the hub subscribes (every
client would have to know it); serving no HTTP until the services are up
(events are accepted from the first moment on purpose); a test that posts again
until a frame comes (it would hide a gap the dashboard has too).

## D348 -- The credentials a request gives its hosted tools are replaced before captured content is stored

**Date:** 2026-12-30
**Decision:** where a request hands its provider a credential so that a tool
the provider runs can reach something (an MCP server's token and headers, a
search API's key, a container's domain secret), the sensor stores `<redacted>`
for its value and an address in its shown form, also in an error that quotes
them. ARCHITECTURE, "Credentials for hosted tools", lists the fields. It is the
one exception to storing exactly what the provider received; the provider's
shape and every other value stay.
**Why:** such a value opens a system outside the conversation, and with capture
on everyone who may read prompts could read it. It tells a reader nothing about
the call; which tool the model was offered, and with what kind of key, still shows.
**Rejected alternative:** storing the request as sent (a live credential at
rest, in every backup); dropping the whole tool entry (nobody could see that the
tool was offered); replacing the values on the server (they would have left the
process, and lie in the message bus's file for days); any field named like a
secret (a function's own parameters are content).

## D349 -- One pending stop per session is checked by the statement that writes it, not by a unique index

**Date:** 2026-12-30
**Decision:** a call past a block limit writes a `shutdown` for its session
only while none is pending for it, and the INSERT itself makes that check.
The schema has no unique index for it. Two worker replicas that evaluate two
calls of one session at the same moment can therefore write one stop each.
**Why:** directives never expire, so a database in use can already hold two
pending stops for a session, and creating the index would fail there. An
operator's stop must also be accepted beside the limit's.
**Rejected alternative:** a partial unique index on `session_id` for pending
stops (for both reasons; its migration would first have to delete users'
rows); locking the session's row before the check, which closes the gap
between replicas (one more statement and a lock for every call past a limit,
to save a second stop that does no harm).

## D350 -- The sensor logs a fault's class and place, never its text or a traceback

**Date:** 2026-12-30
**Decision:** a line the Python sensor logs about an exception it caught holds
what it failed to do, the exception's class name and the innermost frame inside
the package (file and line), at every level and whatever `capture_prompts` says,
except the transport's lines that say why the control plane cannot be reached,
which quote the connection's own error. A test reads the source for any other.
**Why:** the exception of a parser, a serializer or a provider SDK quotes what it
was given, and a traceback shows the last line of that text, so both carry a
prompt into the application's log with capture off. The file and line are enough
to find the fault in the sensor's own code.
**Rejected alternative:** a traceback at DEBUG level (an application that turns
debug logging on has not asked for prompts in its log); the text when capture is
on (capture says what goes to Flightdeck, not to a log file); a list of exception
classes thought safe (it is wrong the day an SDK adds a message).

## D351 -- The directive_result of a handler that raised names the exception's class, never its text

**Date:** 2026-12-30
**Decision:** `error` on a `directive_result` is a fixed phrase (such as `handler
not found` or `timeout`) or, when a custom directive's handler raised, the
exception's class name. The text is not sent, with capture on either. A handler
that has something to say about a failure returns it as its `result`.
**Why:** the handler is the application's code, and its exception can quote a
prompt, a tool's input or a customer's record. The event is stored inline in
`events.payload` whatever the capture setting, where content does not belong, and
nothing there marks this field as content that has to be removed.
**Rejected alternative:** the text while capture is on (the field would become
captured content in one mode and not in the other, and capture is about model
calls, which the handler's author does not think of); cutting the text short (the
beginning quotes as well as the rest).

## D352 -- A signal that lands as the main thread enters a blocking call waits for the call; no wakeup fd

**Date:** 2026-12-30
**Decision:** extends D295. The sensor does not close CPython's gap for the
first delivery of a signal: a SIGTERM that arrives between Python's last look
for signals and a blocking call's system call takes effect when the call
returns. It is documented, and a test pins it.
**Why:** the gap is microseconds wide, and every Python program with a signal
handler has it: of signals aimed at it (sent as the process goes to sleep)
about 1 in 10,000 landed there, on 3.11 and 3.15 alike, with no sensor.
**Rejected alternative:** `signal.set_wakeup_fd`, read by another thread: a
process has one, which asyncio takes for its own signal handlers and leaves
unset after them, and a forked child has the same one until a fork hook clears
it, so a SIGTERM the child gets before that is read in the parent as its own.
Blocking the signal in every thread and waiting for it in one
(`signal.sigwait`): child processes inherit the block, so a program the
application starts no longer stops on SIGTERM.

## D353 -- The query API takes a UUID in the canonical form only and answers 400 for any other

**Date:** 2026-12-31
**Decision:** an id the query API looks up in a UUID column (path, query or
body) must have the 36-character 8-4-4-4-12 form, its hex digits in upper or
lower case. The handler answers anything else with a 400 that names the id,
on both databases, before a store is asked.
**Why:** for one malformed id Postgres answered 500, SQLite mostly 404 or an
empty list. The other forms Postgres reads (no hyphens, braces) worked on that
database only, and only where no handler checked yet. Ingestion refuses them in
an event's `session_id`, `agent_id`, `parent_session_id` and
`directive_session_ids`, and nothing of the project's own sends them.
**Rejected alternative:** reading every form Postgres reads, on both databases.
SQLite keeps ids as text and has no UUID parser, so the stores, which only
lower-case an id, would need a copy of Postgres' own, and one id would appear
in more spellings in URLs, logs and the answers that repeat the id asked for.

## D354 -- The OTLP receiver replaces hosted tools' credentials in tool definitions, and what it recognises as a provider's refusal

**Date:** 2026-12-31
**Decision:** extends D348 to what agent frameworks export over OpenTelemetry. As
a record is read, credentials in tool definitions are replaced by the sensor's rule,
and a tool's result that holds an SDK's error sentence by `<redacted>`. A failed agent
or tool span's error is, by the staging store and again at assembly, when a failed model
call lies below it, its class or text is a provider SDK's, or it names no class (but for
sentences the OpenAI Agents SDK words itself).
**Why:** a refusal can quote the request. With one that did, runs of all four mapped
frameworks left invented credentials in an agent's error, a tool's result or messages.
**Not caught:** a refusal without such a sentence that a tool returns, one a model
repeats, and an unknown class that wraps one; ARCHITECTURE (GenAI dialect > Capture).
**Rejected alternative:** searching for the credentials, as the sensor does: the
receiver never gets the call's arguments. Dropping every error text and tool result:
a tool's own error says what went wrong.

## D355 -- The MCP policy holds every request of a session, at the one method they all go through

**Date:** 2026-12-31
**Decision:** the sensor holds each request a `ClientSession` sends to the MCP
policy, in `send_request`, and in `listen` for the one request that goes past it.
The handshake, `ping` and notifications are exempt. A request with no
`originating_call_context` of its own gets the new value `other_request`, and its
JSON-RPC method as `tool_name`.
**Why:** six methods were held, and a tool called as a task, a completion, a
subscription or a request the application built itself reached a blocked server.
An operator who blocks a server means all of it.
**Rejected alternative:** a longer list of methods (the SDK adds some with each
release, and a request built by hand is in no list); refusing the handshake (the
refusal and its event could not name the server, which only the handshake tells);
the nearest of the seven values for the others (an operator who filters by
`read_resource` would find a log level).

## D356 -- A deny entry for a reported name applies to every server that reports it; an allow entry allows none with an address

**Date:** 2026-12-31
**Decision:** in the sensor `named://unidentified/<name>` entries also apply to a
server known by its URL or command. The name resolves like any address, flavor before
global, and counts when a deny entry decides; the stricter of that and the decision by
address holds, and the event names its entry.
**Why:** operators write such an entry for the address the sensor shows. Once a sensor
knew the server's URL the entry matched nothing, and an update reached a server that was
blocked. A name can refuse, but not allow: any server can report any name.
**Rejected alternative:** the address alone, with a note to rewrite entries first (who
misses it has an open server and no event); a global deny entry whatever the flavor says
(no form of the flavor's exception would hold for old and new sensors at once); allowing
by name (a way past an allowlist); the rule in `/resolve` and the plugin (the name they
get is a label or a configuration's key, not what a server reported).

## D357 -- A credential given to a hosted tool or an MCP server is taken out of later content too

**Date:** 2026-12-31
**Decision:** extends D348. With capture on, the sensor remembers, in memory
only, the credentials that calls give hosted tools and applications give MCP
servers, and replaces them in what it captures afterwards, in any session of the
process: at least the latest 256 sets. When it fails to note them or to search an
event, the call or the event goes without its content. ARCHITECTURE, "Credentials
for hosted tools", lists what it cannot see.
**Why:** a refusal can quote the request, and its text travels. The OpenAI
Agents SDK 0.20 writes a sub-agent's exception into its parent's next request;
httpx names an MCP server's whole URL in an error.
**Rejected alternative:** patterns for what looks like a key (they miss a
tenant's own tokens); replacing on the server (the value would have left the
process); a longer minimum length, or a list of common words beyond flags such as
`false` (no rule tells a header's `production` from a weak password).

## D358 -- The oldest anthropic the sensor supports is 0.87, and the oldest litellm 1.95.0

**Date:** 2027-01-01
**Decision:** supersedes D300's `anthropic>=0.86` and the 0.86.0 its canary runs on,
and D191's `litellm>=1.83.0`. The extras require `anthropic>=0.87` and
`litellm>=1.95.0`, and CI's SDK-floors lane, the canary included, runs on 0.87.0 and
1.95.0. Its openai is 2.20.0, the oldest litellm 1.95.0 installs with; the openai
extra stays at 1.26 (D250).
**Why:** anthropic 0.86.0 has published advisories that 0.87.0 fixes, and every stable
litellm from 1.83.0 to 1.94.3 has one that 1.95.0 fixes. On this date PyPI lists three
for 1.95.0 (CVE-2026-84377, CVE-2026-89032, CVE-2026-114612), all about attacks by
users of LiteLLM's proxy server, which the sensor does not use.
**Rejected alternative:** `litellm>=1.101.3`, the lowest later stable release with none
listed. It shuts out applications that pin 1.95.0 to 1.101.2 over a server the sensor
does not use, and still admits 1.102.0 and 1.103.0, which have one of the three.

## D359 -- An undelivered directive expires after seven days, and the reads decide it

**Date:** 2027-01-01
**Decision:** a directive nobody fetched within seven days
(`storage.DirectiveLifetime`) is neither delivered nor pending, whatever its action
and issuer. The statements that look for a pending one compare `issued_at`; nothing
marks or deletes the row. D349's reason "directives never expire" no longer holds; its
decision does, since two stops can still be pending within the seven days.
**Why:** a session id can come back weeks later, and the resumed run was stopped by
what an operator had decided about the earlier one. Seven days outlast a weekend.
**Cost accepted:** an expired warn or degrade is not written again while the worker
remembers having written it; a block limit's stop is, by the next call.
**Rejected alternative:** one day, the reaper's default for a silent run (a Stop of Friday
would be gone on Monday, and nobody told); ending a directive with its session (the same
loss); an `expires_at` column or a sweep (a migration and writes for one comparison).

## D360 -- The Agents page has a listing endpoint of its own

**Date:** 2027-01-01
**Decision:** `GET /v1/agents/families` lists every agent of the fleet in whole families,
with the page's filters, search, sorts and facets. `GET /v1/agents` and `GET /v1/fleet`
stay as they are. The store reads one light row per agent and the newest runs of each,
and matches, groups, sorts and cuts the page in Go.
**Why:** the page worked on the 200 agents seen most recently, so others could not be
found. Which agent heads a family depends on which of its ancestors match, a page must not
split a family, and the facets count every agent: each needs the whole roster for any page.
With 5,000 agents and 100,000 runs an answer took 0.2 to 0.3 s on both databases, and up to
2.7 s sorted by a 7-day figure (cost, over 500,000 calls in the week).
**Rejected alternative:** more parameters on `/v1/agents` (it pages agent by agent, and its
`os` matches any run of an agent, the page's the run its row shows); deciding in SQL (a
recursive walk per request, and the storage module's `ILike` folds ASCII letters only); all
agents in the browser (megabytes per visit); re-sorting live (rows moved under the pointer).

## D361 -- A failed stream's llm_error carries its tokens' cache split and its platform

**Date:** 2027-01-01
**Decision:** extends D245. Beside `error.partial_tokens_input` and `partial_tokens_output`
the sensor sends `partial_tokens_cache_read`, `partial_tokens_cache_creation` and
`partial_tokens_cache_creation_1h`, and `provider_metadata.platform`, each as the call's
`post_call` would have reported it (through litellm neither the one-hour share nor the
platform). The worker stores them where a `post_call`'s are, so the cost formula is unchanged.
Ingestion refuses a count that is not a whole number from 0 to 2^53 and a one-hour share
above the cache writes. An event without them is stored and priced as before; no backfill.
**Why:** the cache reads of the sensor's failed streams were priced at the input rate, ten
times the cached one on many models and up to fifty by the price table, and never from a
cloud platform's price list.
**Rejected alternative:** top-level `tokens_cache_*` (the split would sit apart from the counts
it splits, and the sensor's `llm_error` already sends that pair as 0); the worker taking the
platform from the session's latest `post_call`, as it does an older event's billing mode
(wrong when a session's clients differ, and there is none when its first call fails).

## D362 -- A framework tool's tool_call is sent when the tool has ended, with its outcome

**Date:** 2027-01-02
**Decision:** extends D189: still one event per call, but the `tool_call` of a tool the
agent's framework runs in the process (OpenAI Agents SDK function tools, a LangGraph
`ToolNode`'s tools, a CrewAI agent's tools) is kept in the sensor until the tool has run,
then sent with `duration_ms`, `latency_ms`, the failure in `error` and, under capture, the
output. A call whose tool does not run or does not end is sent as the model asked for it,
when the run or the session ends at the latest.
**Why:** sent before the tool ran, the event said neither that it raised nor how long it
took. `mcp_tool_call` and the plugin's and the Claude Agent SDK's `tool_call` also wait for
the outcome, and no message that arrives later amends a stored event.
**Cost accepted:** such a call appears in the live feed when the tool ends, not when the
model asks, and a process killed with SIGKILL during the tool loses it.
**Rejected alternative:** sending the event at once and the outcome in a second message,
folded in by call id (a new wire message, an update in both databases, an answer for an
outcome that arrives first, a feed that replaces rows); a second event per run (breaks D189).

## D363 -- The live stream is batched in the page, and the hub sends one message per notification

**Date:** 2027-01-02
**Decision:** the hub broadcasts each fleet notification as a message of its own, in the
shape it had. The dashboard takes them in batches: every message, in order, one render per
batch, then 250 ms to itself, or as long as the batch took if that is longer (a pause or an
agent summary's answer applies what waits sooner). The hub still drops a client whose queue
of 64 messages is full. The queue comes on top of the connection's buffers, so only a client
that stopped reading, or whose link is slower than the stream, fills it; a burst does not.
**Why:** the render per message was the cost, not the message (at most 0.1 ms to apply). In a
burst of 2,050 events a page that renders for each was still taking messages in more than a
minute after the last event was stored; with batches it has them all as they are stored. In
one of 8,000 the hub dropped it after 2,336 and 2,388 messages (two runs); with batches it
took in every one. Both answer a person's click within a third of a second, since the browser
puts input first; a browser test's click, which needs several answers from the page, waited
7.7 to over 30 s without batches and 0.3 to 0.7 s with them.
**Rejected alternative:** the hub gathering each run's events per interval. It could do with
three reads per run and interval instead of three per event, and send the session once for
them, but it needs a new message shape, holds every client to one interval and alone still
costs the page a render per busy run and interval. Reopen it when those reads load the
database, or when slow links get dashboards dropped (measured on loopback only).
