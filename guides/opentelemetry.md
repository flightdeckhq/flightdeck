# OpenTelemetry into Flightdeck

Flightdeck's ingestion API receives OpenTelemetry on `/ingest/v1/logs` and
`/ingest/v1/traces` (OTLP over HTTP, protobuf or JSON, gzip or not). Two
producers are mapped: Claude Code's own telemetry, for the runs the Claude
Code plugin does not see, and the GenAI spans the agent frameworks below
export. Both observe only: no Stop, no token budget, no directive reaches
such a session. The sensor and the plugin are the live, enforcing paths;
report a run one way, since a run reported twice counts twice.

## Attributes in a request header

Needs Flightdeck v0.12.0 or later. An exporter that lets you set request headers but no resource attributes can declare Flightdeck's keys in one:

```
X-Flightdeck-Attributes: flightdeck.capture_prompts=true,flightdeck.user=ana,host.name=ana-laptop
```

- The keys are `flightdeck.capture_prompts`, `flightdeck.flavor`, `flightdeck.billing_mode`, `flightdeck.user` (the user of the agent, instead of the one the telemetry names) and `host.name`; others are ignored. The syntax is that of `OTEL_RESOURCE_ATTRIBUTES`: commas between items, values percent-encoded, at most 2 KiB. All five also work as resource attributes.
- A key in the header replaces the resource's. Capture is the exception: `flightdeck.capture_prompts=false` on either side keeps content out, and so does a server that stores none ([below](#storing-no-content-from-opentelemetry)).
- A header Flightdeck cannot read is ignored whole and capture is then off; the export response (`partial_success`) says why.
- The header speaks for everything in the request. Do not set it on a collector that forwards for several machines or users: they would all show as one agent.
- In `OTEL_EXPORTER_OTLP_HEADERS`, percent-encode the value, commas and equals signs included: `Authorization=Bearer%20ftd_...,X-Flightdeck-Attributes=flightdeck.capture_prompts%3Dtrue%2Cflightdeck.user%3Dana`.

## Storing no content from OpenTelemetry

Needs Flightdeck v0.12.0 or later. By default content (prompts, responses, tool input and output, error text) is stored when the exporter declares `flightdeck.capture_prompts=true`. Whoever runs the server can turn that off for every OpenTelemetry source at once:

```bash
flightdeck --otlp-content off
```

No exporter, header, repository setting or token overrides it. Sessions, tokens, costs and tool names are stored as before, and an exporter that declares capture is told in its export response that the content was not stored. The sensor and the Claude Code plugin do not report over OpenTelemetry, so their own capture settings still apply.

How to set it:

- **As a service:** `flightdeck service install --otlp-content off`, with your other flags. Repeat it every time you run `service install`: the command keeps only the flags you give it, so without this one content is stored again. It prints a warning when the service it replaces had the flag.
- **Homebrew:** `brew services` cannot pass the setting. Stop that service (`brew services stop flightdeck`) and run `flightdeck service install --no-brew --otlp-content off`.
- **Docker and Compose:** `FLIGHTDECK_OTLP_CONTENT=off`, with `docker run -e` or in `docker/.env`.
- **Helm:** `flightdeck.otlpContent: "off"`.

An older binary refuses to start on the flag but ignores the variable. To check that the setting is in force, look for `otlp content capture` with `setting=off` in the server's log; ingestion and the workers log it once each at start.

What changes when you turn it off, and what does not:

- Content that had arrived but was not stored yet is dropped too.
- Content stored before stays in the database.
- Events already accepted, with their content, stay in the message bus's file until its age limit (72 hours by default). The API does not serve them.
- With several pods, it holds for all traffic once every pod has restarted.
- A session that began with capture on still says so, but its later events carry no content.
- After you go back to `declared`, sessions that began while it was off stay without content; new ones capture again.

## Claude Code over OpenTelemetry

Claude Code exports OpenTelemetry of its own, and Flightdeck's ingestion API receives it. This reaches runs the plugin does not see: `claude --bare` (it runs no hooks, a plugin's included), CI jobs and cloud sessions without the plugin, the TypeScript Agent SDK (the sensor covers the Python one), and any Claude Code whose telemetry is pointed at Flightdeck. Set these in the environment Claude Code starts in:

```bash
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_LOGS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=https://flightdeck.example.com/ingest
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer ftd_..."
export OTEL_LOGS_EXPORT_INTERVAL=1000
export OTEL_RESOURCE_ATTRIBUTES="host.name=$(hostname)"
```

- `CLAUDE_CODE_ENABLE_TELEMETRY=1` turns Claude Code's export on.
- `OTEL_LOGS_EXPORTER=otlp`: every event Flightdeck stores comes from Claude Code's log events (prompts, model calls with tokens, TTFT and Claude Code's own cost, tool calls, denied tools, API errors, sub-agents). Leave `OTEL_METRICS_EXPORTER` and `OTEL_TRACES_EXPORTER` unset: the receiver accepts metrics and traces and counts them in its response, but stores neither.
- `OTEL_EXPORTER_OTLP_PROTOCOL`: Claude Code 2.1.323 and later default to `http/protobuf`; an older one has no default, so keep setting it. `http/protobuf` and `http/json` both work, gzip-compressed or not; `grpc` does not, since the receiver speaks OTLP over HTTP only.
- `OTEL_EXPORTER_OTLP_ENDPOINT`: the exporter appends `/v1/logs`, which the edge proxy routes to ingestion. On the dev stack: `http://localhost:4000/ingest`.
- `OTEL_EXPORTER_OTLP_HEADERS`: a Flightdeck token, the kind the sensor and the plugin use (`tok_dev` on the dev stack).
- `OTEL_LOGS_EXPORT_INTERVAL=1000`: Claude Code sends logs in batches every 5 seconds and flushes at exit under a short timeout, so a `claude -p` or Agent SDK run that is killed, or slow to flush, can lose its last batch. A 1-second interval narrows that window; an interactive session can keep the default.
- `OTEL_RESOURCE_ATTRIBUTES`: Claude Code sends no host name by itself, so without `host.name` all of a user's machines are one agent, `<user>@unknown`. On Claude Code 2.1.326 and later `OTEL_RESOURCE_INCLUDE_HOST=1` sends the machine's own name instead; a repository cannot set it, and it works in server-managed settings, where one `host.name` would be the same for every machine. It also sends the machine id, which Flightdeck does not store. The same comma-separated list takes Flightdeck's own keys: `flightdeck.flavor` (default `claude-code`), `flightdeck.billing_mode`, `flightdeck.user` (the user of the agent; needs Flightdeck v0.12.0 or later) and `flightdeck.capture_prompts` (below). The billing mode defaults to `subscription`; set `metered` for a run that pays per token, so its cost counts toward estimated cost. A `claude --bare` run always does: it signs in only with `ANTHROPIC_API_KEY`, an `apiKeyHelper` or a cloud provider's credentials, never a claude.ai login.
- `OTEL_SERVICE_NAME`, if you set it, becomes the flavor unless `flightdeck.flavor` is set. This, and Claude Desktop's Code tab (which names itself `claude-code-desktop` and shows as `claude-code`), need Flightdeck v0.12.0 or later: up to v0.11.0 leave the variable unset, since a session under any other service name is rejected (`source "<name>" is not mapped`).

**Tool names and details (opt-in).** To see which MCP server and tool a call used, set `OTEL_LOG_TOOL_NAMES=1` (Claude Code 2.1.352 and later): it sends the names of MCP servers and tools without any input. `OTEL_LOG_TOOL_DETAILS=1` does more. It makes Claude Code name an MCP tool call's server and tool, which Flightdeck puts on the `mcp_tool_call` and on a denied call's signal (without them the call is a `tool_call` named `mcp_tool`), and a custom sub-agent by its name rather than `custom`. It also sends each tool's parameters and input, such as a Bash command line, and a failed tool's error text. Flightdeck stores a tool's input and a failed tool's error text only on a session whose `flightdeck.capture_prompts` is `true`, and a repository can set that flag (below) unless managed settings, or `--settings`, set `OTEL_RESOURCE_ATTRIBUTES`.

**What a repository can change.** Claude Code applies the `env` of a repository's `.claude/settings.json` and `.claude/settings.local.json` over your shell, but ignores there the variables that turn telemetry on or choose where it goes and what content it carries: `CLAUDE_CODE_ENABLE_TELEMETRY`, the exporter selectors, the `OTEL_LOG_*` content switches and the `OTEL_EXPORTER_OTLP_*` endpoint, header and protocol variables (Claude Code 2.1.282 and later). Of those, a repository can only switch an exporter or a content switch off, and only over your user settings. Two variables Flightdeck reads stay open to it: `OTEL_RESOURCE_ATTRIBUTES`, whose value replaces yours, so it can set `flightdeck.capture_prompts=true`, a flavor or a host; and `OTEL_SERVICE_NAME`, which can only change its runs' flavor (up to Flightdeck v0.11.0 it can keep them out of Flightdeck). Prompt text, tool inputs and a failed tool's error text still reach Flightdeck only when your own `OTEL_LOG_USER_PROMPTS` and `OTEL_LOG_TOOL_DETAILS` send them, gates a repository cannot open; an API error's message, up to 200 characters, needs only the capture flag. Only managed settings, or JSON passed with `--settings`, outrank a repository's settings. `--setting-sources user` leaves them out, and with them the repository's CLAUDE.md, rules, skills, commands, agents and hooks (checked on Claude Code 2.1.316).

What the dashboard shows for such a session:

- A `claude_code` session (`agent_type=coding`) with an `OTEL` pill beside its Claude Code pill, and "via OpenTelemetry" in its run drawer. Its agent is `<user>@<host>`, the user being `flightdeck.user` when you set it, else the signed-in `user.email` (personal data, stored on the agent), else the account id, else `unknown`.
- It observes only: no Stop, no Stop All and no custom directive reaches it.
- Content stays off unless the exporter asks for it twice: `flightdeck.capture_prompts=true` (not `1`) in `OTEL_RESOURCE_ATTRIBUTES` turns capture on for the session, and Claude Code then sends the prompt text only with `OTEL_LOG_USER_PROMPTS=1`, and tool inputs and a failed tool's error text only with `OTEL_LOG_TOOL_DETAILS=1`. An API error's message, up to 200 characters, needs only the capture flag, which a repository can set (above). With capture off, Flightdeck stores names, ids, counts, durations and whether each call succeeded. The settings Claude Code runs with decide this (see What a repository can change, above), unless the server runs with `--otlp-content off`, which stores no content whatever they say ([above](#storing-no-content-from-opentelemetry)). `OTEL_LOG_USER_PROMPTS=1` also makes Claude Code send response text, which Flightdeck does not store; `OTEL_LOG_ASSISTANT_RESPONSES=0` keeps it off the wire.
- Running the plugin as well is safe. When the plugin, or the sensor's Agent SDK interceptor, already reports the Claude Code session, its OpenTelemetry records are dropped (counted as rejected in the export response), so nothing is counted twice. The check runs on the session's first export, so a session whose telemetry arrives before the plugin's first event is reported by both.
- Claude Code sends no event when a session ends. The session goes `stale` after 2 minutes without a record and `lost` after 30, and the workers close it 24 hours after its last record by default (`FLIGHTDECK_ORPHAN_TIMEOUT_HOURS`, `close_reason=orphan_timeout`). A record that arrives later reopens it.
- Each sub-agent is a child session, labeled with its type as `agent_role`, that closes when Claude Code reports the sub-agent completed; one resumed with `SendMessage` reopens its child session. Claude Code 2.1.310 and later tags a sub-agent's log events, so `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA` is not needed: it adds traces, which Flightdeck does not store.

If no session appears, start Claude Code with `--debug-file <path>`: the log names the exporter's failures in `[3P telemetry]` lines. Under the Agent SDK, set `CLAUDE_CODE_OTEL_DIAG_STDERR=1` and read them through the SDK's `stderr` option (TypeScript) or callback (Python).

Rolling it out:

- **Across an organization**, put the variables in the `env` block of Claude Code's managed settings (a managed settings file or server-managed settings). Managed settings outrank every other source, and Claude Code 2.1.217 and later also removes a developer's own endpoint variables, so the export cannot be pointed elsewhere. Set `OTEL_RESOURCE_ATTRIBUTES` there too, so a repository cannot change it (above); up to Flightdeck v0.11.0 also `OTEL_SERVICE_NAME=claude-code`, without which a repository can keep its runs out. The managed `OTEL_RESOURCE_ATTRIBUTES` replaces each machine's own, and no shell expands a settings file, so write `host.name` into each machine's managed settings file. Server-managed settings are the same on every machine, so pinning `OTEL_RESOURCE_ATTRIBUTES` there makes every session `<user>@unknown`, unless you set `OTEL_RESOURCE_INCLUDE_HOST=1` beside it (Claude Code 2.1.326 and later). From Claude Code 2.1.223, managed sources merge `env` variable by variable, and `OTEL_RESOURCE_ATTRIBUTES` sits outside the telemetry variables that must come from one source, so server-managed settings can carry the export while each machine's own managed settings file carries `OTEL_RESOURCE_ATTRIBUTES` with its `host.name`. A token made for the rollout can be revoked on its own. Ingestion allows each token 1000 events a minute (`FLIGHTDECK_RATE_LIMIT_PER_MINUTE`, counted per replica), shared with the sensor and the plugin, so a large rollout may need a higher budget or a token per team.
- **In GitHub Actions**, `anthropics/claude-code-action` passes nine telemetry variables from the step's `env` to Claude Code: `CLAUDE_CODE_ENABLE_TELEMETRY`, `OTEL_METRICS_EXPORTER`, `OTEL_LOGS_EXPORTER`, `OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_METRIC_EXPORT_INTERVAL`, `OTEL_LOGS_EXPORT_INTERVAL` and `OTEL_RESOURCE_ATTRIBUTES`. This example sends the export through them and pins `OTEL_RESOURCE_ATTRIBUTES`, which a repository could set, with `--settings` in `claude_args`:

  ```yaml
  - uses: anthropics/claude-code-action@v1
    env:
      CLAUDE_CODE_ENABLE_TELEMETRY: "1"
      OTEL_LOGS_EXPORTER: otlp
      OTEL_EXPORTER_OTLP_PROTOCOL: http/protobuf
      OTEL_EXPORTER_OTLP_ENDPOINT: https://flightdeck.example.com/ingest
      OTEL_EXPORTER_OTLP_HEADERS: Authorization=Bearer ${{ secrets.FLIGHTDECK_TOKEN }}
      OTEL_LOGS_EXPORT_INTERVAL: "1000"
    with:
      anthropic_api_key: ${{ secrets.ANTHROPIC_API_KEY }}
      claude_args: |
        --settings '{"env": {"OTEL_RESOURCE_ATTRIBUTES": "host.name=github-actions,flightdeck.billing_mode=metered"}}'
  ```

  The run pays with an API key, hence `metered`; leave it out for `claude_code_oauth_token`. The Action also loads the repository's settings (on a pull request, the base branch's: it restores `.claude/` and `CLAUDE.md` from the base branch before Claude Code starts), which outrank the step's `env` and the `settings` input, so the repository's committed settings can set `OTEL_RESOURCE_ATTRIBUTES` for the run, and with it content capture, the host and the billing mode. The `--settings` pin outranks them without dropping any of the repository's settings; `--setting-sources user` in `claude_args` also shuts them out, but drops the repository's CLAUDE.md, rules, skills, commands, agents and hooks too. `OTEL_SERVICE_NAME`, which a repository can set as well, changes only the flavor; up to Flightdeck v0.11.0 pin it to `claude-code` in the same place. Send any other variable, such as `OTEL_EXPORTER_OTLP_COMPRESSION`, through the `env` of the `settings` input, which the Action writes to the runner's user settings. The runner must reach your Flightdeck deployment.
- **Cloud sessions** (Claude Code on the web) read the variables from your organization's server-managed settings, which reach every cloud session except Claude Tag channel sessions. Claude Code's documentation advises against putting a credential such as the token in a cloud environment's own variables, since anyone who uses the environment can read them, and those variables are the only route to Claude Tag sessions. The session's network must reach your Flightdeck host: add its domain to the environment's allowed domains if its network access level does not cover it.
- **The TypeScript Agent SDK** runs the Claude Code CLI, which does the exporting: set the variables in the process environment, or in `options.env`, which replaces the inherited environment, so spread `process.env` into it. The name you give the service with `OTEL_SERVICE_NAME`, as Anthropic's Agent SDK observability guide suggests, is the flavor (up to Flightdeck v0.11.0 leave it unset and set `flightdeck.flavor`). An app that pays with an API key also sets `flightdeck.billing_mode=metered`.

The receiver accepts an uncompressed request body up to 16 MiB (4 MiB up to v0.11.0), or a gzip body up to 4 MiB that inflates to at most 16 MiB, and Flightdeck itself needs no setting for it. A proxy you put in front must let bodies of 16 MiB through on `/ingest/`; the Helm chart's `values.prod.yaml` sets this for ingress-nginx. A body must arrive within 10 seconds, and bodies over 4 MiB are read two at a time; an exporter that finds both places taken is told to retry (503). With content logging on, a batch carries prompts, responses (each cut at 60 KB by default) and tool parameters, so a backlog can pass the limit; the receiver then answers 413 and the exporter drops the whole batch. Add `OTEL_EXPORTER_OTLP_COMPRESSION=gzip` when capture is on.

## Agent frameworks over OpenTelemetry

Pydantic AI, Strands Agents, the OpenAI Agents SDK (through `opentelemetry-instrumentation-openai-agents-v2`) and Google ADK export OpenTelemetry GenAI spans, and the ingestion API maps them: each agent becomes a session (a sub-agent a child session), with its model calls, tokens, tool calls and hand-offs. These sessions observe only (no Stop, no token budget), land as `client_type=otlp`, and appear 3 to 30 seconds after the run ends. Set the exporter environment before the framework is imported:

```bash
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=https://flightdeck.example.com/ingest
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer%20ftd_..."
export OTEL_RESOURCE_ATTRIBUTES="flightdeck.flavor=my-app,host.name=$(hostname),flightdeck.capture_prompts=true"
export OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true
```

Then turn on the framework's tracing:

- **Pydantic AI:** a global `TracerProvider` with an OTLP span exporter, and `Agent.instrument_all()`.
- **Strands Agents:** `StrandsTelemetry().setup_otlp_exporter()`.
- **OpenAI Agents SDK:** a global `TracerProvider` with an OTLP span exporter, and `OpenAIAgentsInstrumentor().instrument()` from `opentelemetry-instrumentation-openai-agents-v2`. The SDK also exports its traces to OpenAI by default; call `set_trace_processors([])` before `instrument()` to turn that off, as playground script 34 does (the instrumentor adds its processor to the existing ones, so calling it afterwards drops the Flightdeck export too). Its successor, `opentelemetry-instrumentation-genai-openai-agents`, is not mapped yet.
- **Google ADK:** `adk web` and `adk api_server` set it up, or call `maybe_set_otel_providers()` from `google.adk.telemetry.setup`. ADK sends each model call's content as a log record on `/v1/logs`, so a setup of your own needs a logs exporter as well as a span exporter. A tool call's input and output come with the model call after it, so the last tool of a run, or a transfer to another agent, shows neither; `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=SPAN_AND_EVENT` makes ADK put them on the tool's own span as well, so those tools show theirs too (up to Flightdeck v0.12.2 a tool call showed them only with that value or `SPAN_ONLY`).

`flightdeck.capture_prompts=true` keeps message content (unless the server [stores none](#storing-no-content-from-opentelemetry)), and `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true` makes the OpenAI Agents instrumentation and ADK send it (Pydantic AI and Strands send it by default). `flightdeck.agent_type` (`coding` or `production`, default `production`) and `flightdeck.billing_mode` are read as for Claude Code, but the billing default here is `metered`, not Claude Code's `subscription`. Playground scripts 32 to 35 show the setup per framework. When the sensor already reports the same run, leave the exporter off: both paths count it ([#279](https://github.com/flightdeckhq/flightdeck/issues/279)).

Two things of a run are replaced before it is stored, with capture on too (up to Flightdeck v0.12.1 they were stored as sent):

- **A hosted tool's credentials.** The token, headers and URL secrets a tool definition gives an MCP server, and the keys of a hosted search, are stored as `<redacted>`, and the server's URL without its password and query. A key in that URL's path, in a prompt or in a function's arguments is still stored.
- **A provider's refusal.** When a model call fails, the provider's text can quote the request, credentials included. A failed agent, a tool that ran one, or a tool that called a provider itself then shows its error class and `<redacted>` in place of the text. So does a tool's result, there and in later calls' messages, when it holds the sentence an SDK puts such a text in (`Error code: 400`, `400 INVALID_ARGUMENT.`, `litellm.BadRequestError:` and the like), even if the result was a good one. A tool's own error, such as a `ValueError`, keeps its text, but one reported without an error class does not. Your application still gets the provider's text: it is in the exception. Some refusals are still stored: one without such a sentence that a tool catches and returns, such as that of a stream that broke off; one that an error class of your own wraps without the sentence, when no failed model call is in the trace below it; one that a model repeats in its answer; one that your application or a person puts into a prompt; one in a tool's answer of a shape none of these frameworks sends; and one on a span above a failed model call that arrives only after its trace was assembled, when the span itself gives no sign of it. If you give hosted tools credentials, do not let a tool return a model error's text.
