# OTLP fixtures

OTLP/HTTP requests a real agent exported, filtered and scrubbed, one
directory per agent version and scenario. Each scenario directory holds
the requests in the order they arrived (`NNN-<signal>.json` or `.pb`)
and a `manifest.json` that names each file's route, content type and the
encoding it was sent in (protobuf requests are stored uncompressed).

The recorders run the agent with its exporters pointed at a local
recorder on the loopback interface (`tests/otlp/recorder.py`), never at a
Flightdeck stack, and write a scenario only when it passes
`tests/otlp/fixture_checks.py`. They make real model calls, so they are
run by hand, never in CI.

What the texts of a coding agent's recording may say is one rule for both
trees: [What the texts may say](../agents/README.md#what-the-texts-may-say).

## Claude Code

`claude-code-<version>/` is recorded by `tests/otlp/record_claude_code.py`
from `claude -p` runs with Claude Code's telemetry pointed at the
recorder. It never runs your own Claude Code: name a copy, for example
the version's npm package unpacked into a folder of its own.

```
mkdir -p ~/.cache/fd-claude && cd ~/.cache/fd-claude
npm pack @anthropic-ai/claude-code-linux-x64@<version>
tar xzf anthropic-ai-claude-code-linux-x64-<version>.tgz
python tests/otlp/record_claude_code.py --claude ~/.cache/fd-claude/package/claude
```

It needs `ANTHROPIC_API_KEY`, `opentelemetry-proto` and `mcp`. Every
scenario gets a throwaway home and configuration folder and an environment
built from nothing, so your login, settings, plugins and memory files stay
out of it. A scenario is written only when the recording shows what its
row says.

| Scenario | What it exercises |
|---|---|
| `bash-json-prompts` | Bash calls over `http/json`, prompts and responses logged: one refused (it reads outside the working directory), one that succeeds and, since 2.1.358, one that fails |
| `bash-protobuf-gzip` | the same over `http/protobuf` with gzip, prompts not logged; since 2.1.358 on `claude-haiku-4-5`, which has no effort levels, so no `effort` is sent |
| `subagent-json` | a general-purpose sub-agent that runs a Bash call |
| `subagent-resume-json` | a sub-agent that completes, is resumed with `SendMessage` under the same `agent_id`, and completes again: one `subagent_completed` per run |
| `subagent-wake-json` | a sub-agent that stops with its own background Bash task running and is woken when it finishes: no `subagent_completed` at the stop, one at the end |
| `mcp-json` | an MCP tool call to the in-tree reference server |
| `api-error-json` | a request for a model that does not exist |
| `effort-json` | a Bash call at `--effort high` |
| `call-overloaded-json` | a request answered with HTTP 529 twice and then normally: one `api_request`, and no `api_error` for the two refusals |
| `call-gives-up-json` | HTTP 529 until Claude Code gives up, on `claude-sonnet-4-6[1m]`: one `api_error`, whose `attempt` is the number of attempts made and whose `model` keeps the `[1m]` tag |
| `stream-broken-json` | a streamed reply whose connection is lost: an `api_request` with `request_status=failed`, then one without for the next attempt |
| `stream-cancelled-json` | a streamed reply interrupted with SIGINT: an `api_request` with `request_status=cancelled` |
| `tool-names-json` | an MCP call with `OTEL_LOG_TOOL_NAMES=1` in place of `OTEL_LOG_TOOL_DETAILS=1` (the server and tool names arrive in `tool_parameters`, the input does not), and `OTEL_RESOURCE_INCLUDE_HOST=1` (`host.name` and `host.id` in the resource) |
| `auto-mode-json` | `--permission-mode auto`: a judged tool call has a `classifier_verdict` on its `tool_decision` |
| `startup-checks-json` | **not recorded**: edited copies of recorded records, the `api_request` and `api_error` of each kind of start-up check (`query_source` `model_validation`, `quota_check`, `verify_api_key`), before an unchanged prompt and reply. Its manifest has `source` `edited recording` and lists the edits |
| `background-calls-json` | **not recorded**, edited like the one above: an `api_request` with `query_source` `compact`, on another model, before the prompt; the unchanged exchange of `effort-json`; then such an `api_request` and an `api_error` after it |

2.1.316 has the first seven. The four `call-` and `stream-` scenarios run
behind `tests/otlp/anthropic_fault_proxy.py`, which makes the failure
happen and forwards everything else to Anthropic; their records say
`anthropic.custom_base_url=true`.

Beside the keys of `tests/fixtures/agents/README.md`, the manifests of
2.1.358 have `env` (the telemetry settings of the run) and `runs`: the exit
status, and the session, cost and token counts Claude Code itself printed.

### What changed from 2.1.316 to 2.1.358

`python tests/otlp/compare_recordings.py <old> <new>` prints this for any
two versions, by key and without values. In short:

- `api_request` gains `canonical_model`, `context_window_size`,
  `cache_outcome`, `cache_ttl` and, when a reply was cut short,
  `request_status`. `api_error` and the other records that name a model
  gain `canonical_model` too. On `claude-haiku-4-5`, `model` is the dated
  id and `canonical_model` is not.
- `tool_decision` gains `model`, and every record gains
  `anthropic.provider` and `anthropic.custom_base_url`. `retention_sweep`
  is a new record. The `effort` key that is new on `api_request`, its span
  and two metrics comes from the change of model, not of version. The failed
  `tool_result` (`success=false`, `error`, `error_type`) is new in the
  recordings, not known to be new in Claude Code: no tool failed in those of
  2.1.316.
- No record lost a key, except those of a signed-in user (`user.email`,
  `user.account_uuid`, `user.account_id`, `organization.id`): 2.1.358 is
  recorded on an API key, 2.1.316 on a login. Tests that need a signed-in
  user keep to 2.1.316.
- In every recorded scenario the token and cost metrics equal the sums over the
  `api_request` records, as in 2.1.316.
- The only `query_source` values are `sdk` (the conversation) and
  `agent:builtin:general-purpose` (a sub-agent). No start-up check (hence
  the edited `startup-checks-json`) and no
  background request of its own is in any recording (hence
  `background-calls-json`), and auto mode's
  verdicts came with the conversation's own requests.

Old versions stay: clients in the field still send what they show. The texts of
2.1.316 are as they were recorded, on a login and before the
[rule](../agents/README.md#what-the-texts-may-say) was made.
Re-record when a new Claude Code version changes its telemetry.

## Codex CLI

`codex-<version>/` is recorded by `tests/otlp/record_codex.py`: the real
CLI, in the agent sandbox (`tests/agents/README.md`), with its log export
pointed at the recorder and `record_hook.py` registered for its hooks.

```
npm install --prefix ~/.cache/fd-codex --ignore-scripts @openai/codex@<version>
python tests/otlp/record_codex.py --codex ~/.cache/fd-codex/node_modules/.bin/codex
```

It needs `opentelemetry-proto` and `mcp`, which the sensor's dev
dependencies bring. The first seven scenarios make short calls to OpenAI
(`gpt-5.6-luna`) with `OPENAI_API_KEY`. The others run against
`tests/agents/stub_model.py`, and `--stub-only` records just those.

| Scenario | What it exercises |
|---|---|
| `bash-no-content-protobuf` | a shell command with every content switch off; the tool's arguments and output are sent all the same |
| `bash-content-json` | the same with prompts and answers logged, over JSON |
| `subagent-content-protobuf` | a session that starts one sub-agent, with its `SubagentStart` and `SubagentStop` hooks |
| `mcp-json` | three calls of an MCP tool, the second refused by a `PreToolUse` hook: two results |
| `resume-json` | a session that ends and is resumed by a second process, under the same id |
| `model-error-json` | a model that does not exist: over its WebSocket, Codex logs the refusal without an HTTP status |
| `auth-error-json` | a refused key: failed connections before and after the prompt, then failed HTTP requests |
| `http-stream-json` | one call over plain HTTP streaming: `response.completed` is logged twice, once with token counts |
| `stream-failed-json` | `response.failed` on every attempt, each followed by a `response.completed` with an error |
| `http-500-json` | HTTP 500 on every attempt |
| `websocket-426-json` | a refused WebSocket upgrade, after which Codex uses HTTP and the run succeeds |
| `hook-exit-2-json` | a hook program that exits 2 with text on stderr, as a `flightdeck` without `agent-hook` does. `runs` in the manifest has the number of model requests: 0 for the blocked prompt, and one after another without end for the `Stop` hook (the recorder stops it at 5). The same command behind `2>/dev/null \|\| exit 0` changes nothing |

`codex-0.150.0/` holds `bash-no-content-protobuf` only, for what that
older version does differently: it logs a warm-up as a completed call with
9,072 input tokens and no output.

Beside the keys of `tests/fixtures/agents/README.md`, a manifest has
`provider`, `config` (what was in `config.toml`), and `runs`: per process
the session id, the exit code and the token counts Codex itself printed.
Each request has the `X-Flightdeck-Attributes` header it carried and the
time it arrived, and each hook the time it started. The last export of a
run can arrive after its `SessionEnd` hook has started.

A `codex exec` that fails exits without sending its last second of
telemetry. In the runs that fail, the `SessionEnd` hook was therefore held
for 1.5 seconds (`session_end_hook_held_secs`), so that the failure is in
the recording.

Not recorded: a permission request, a compaction, a ChatGPT login.

## Gemini CLI

`gemini-cli-<version>/` is recorded by `tests/otlp/record_gemini_cli.py`:
the real CLI, in the agent sandbox (`tests/agents/README.md`), with the
telemetry block and the hooks `flightdeck connect` writes in its
`settings.json`, the exporter pointed at the recorder, and `record_hook.py`
as the hooks' program. The project is trusted by `trustedFolders.json`.

```
npm install --prefix ~/.cache/fd-gemini-cli --ignore-scripts @google/gemini-cli@<version>
python tests/otlp/record_gemini_cli.py --gemini ~/.cache/fd-gemini-cli/node_modules/.bin/gemini
```

It needs `opentelemetry-proto` and `mcp`, which the sensor's dev
dependencies bring, and Linux or macOS. The first five scenarios make short
calls to Google (`gemini-3.5-flash-lite`) with `GEMINI_API_KEY`. The others
run against `tests/agents/stub_model.py`, and `--stub-only` records just
those.

| Scenario | What it exercises |
|---|---|
| `tool-json` | two model calls with a `read_file` call between them |
| `tool-no-content-json` | the same with `logPrompts` off: prompts, answers and tool arguments are gone, the system prompt is not, and the prompt is still in `process.command_args` |
| `subagent-json` | a sub-agent. Its calls carry `role=subagent` and a `prompt_id` of `<agent id>#<turn>`; `metadata` of the `invoke_agent` call holds the agent id. Every hook has the root's session id |
| `mcp-json` | a call of an MCP tool; the `BeforeTool` hook gets `mcp_context` |
| `api-error-json` | a model that does not exist: `api_error` with status 404, exit status 1 |
| `subagents-at-once-json` | two sub-agents of one name at the same time. The stub holds each answer until both have asked, so the run is proof that they overlap |
| `mcp-denied-json` | the MCP call denied by the hook: a `tool_call` without a `decision`, with `error_type=policy_violation` and the error `Tool execution blocked: <our sentence>` |
| `retry-json` | HTTP 503 once: `api_error`, then a pair for the second attempt |
| `stop-json` | `continue: false` at `BeforeAgent`, `BeforeModel` and `BeforeTool`, a process each. All exit 0, and each reports its prompt and its `SessionEnd` hook. The stopped tool has `error_type=stop_execution` and the error `Agent execution stopped by hook: <our sentence>` |
| `stop-in-subagent-json` | a stop given inside a sub-agent at `BeforeTool`, and repeated at `BeforeModel`: no model call follows, and both agents end |
| `resume-json` | a session resumed by a second process (`--resume latest`) under the same id, with the same `prompt_id` |
| `dotenv-endpoint-json` | `OTEL_EXPORTER_OTLP_ENDPOINT` in the project's `.env`: every request went to that address with the token saved for ours, and none to ours |
| `terminal-clear-resume-json` | two prompts, `/clear`, a prompt, `/resume` to the first session, a prompt, `/quit`, in a terminal. `/resume` changes `session.id` and runs no hook; the `prompt_id` counter starts again; the resource keeps the first id throughout |
| `terminal-reject-json` | a shell command the user refuses with Escape: `decision=reject`, `success=false`, and no `error` or `error_type` |

In a terminal, `/quit` runs the `SessionEnd` hook three times, and two of
the three are in the telemetry.

A manifest has the keys of the Codex ones. `runs` holds the session, the
exit status and the counts Gemini CLI itself printed (headless runs only),
the number of the stub's model requests, and what the hooks answered. In
every scenario the counts of the `gemini_cli.token.usage` metric equal the
sums over the `api_response` records.

`[opaque]` stands for a thought's signature. The recordings of 0.74.1 hold
`[dropped by the recorder]`, without a length, for Gemini CLI's own system
prompt and list of tools: they were cut before the rule for texts was made.

Measured with 0.74.1 on Linux, against the stub:

- With nothing listening at the telemetry address, a headless run took 9.3
  and 10.4 s instead of 2.0, `/clear` 7.9 and 8.4 s instead of 0.2, and
  `/quit` 7.9 and 8.2 s instead of 0.4.
- With one 3.6 MB image in the conversation the last `request_text` was 4.8
  MB and the transcript file 9.6 MB; with three, 14.4 and 28.8. The file is
  twice the text. A request to the exporter's address holds every call of
  one second: the three-image run, whose calls the stub answers at once, sent
  one of 29.1 MB.

Not recorded: a Google sign-in, Vertex AI, `/model`, a compression, `ask`
answered in a terminal.

## Agent frameworks (GenAI semantic conventions)

`pydantic-ai-<version>/`, `strands-agents-<version>/`,
`openai-agents-<version>/` and `google-adk-<version>/` are recorded by
`tests/otlp/record_genai.py`, which runs one small program per framework
(`tests/otlp/genai/run_*.py`) with OpenTelemetry's traces, logs and
metrics exported to the recorder. Each framework's own instrumentation
is used, set up the way it documents; the OpenAI Agents SDK has none of
its own, so OpenTelemetry's `opentelemetry-instrumentation-openai-agents-v2`
traces it. Pydantic AI calls Anthropic's `claude-haiku-4-5`, the others
OpenAI's `gpt-4o-mini` (Google ADK through LiteLLM), and in the
`gemini-protobuf` scenarios all but the OpenAI Agents SDK call Google's
`gemini-3.1-flash-lite`. Each `manifest.json` adds the framework, instrumentation, model, the
environment switches the run set, how the run ended, and the package
versions it ran with. The current versions' manifests, and those of the
older cache and model-error scenarios, also hold `provider_calls`: what
the provider itself answered each call (route, HTTP status, its `usage`
object, or the error's type and code). `tests/otlp/genai/provider_tap.py` reads them off the HTTP
responses in the runner, keeping nothing else of a response. It reads a
streamed response to its end before handing it on, so in a run with
the tap installed a stream's time to first token (Strands'
`gen_ai.server.time_to_first_token`, Pydantic AI's
`gen_ai.response.time_to_first_chunk`) is close to its whole duration. The
manifests are checked like the request files.

`genai_refused_calls.json` is not a recording of a provider but of the four
instrumentations when a provider refuses a call. A stand-in on 127.0.0.1
answered the frameworks' own SDKs with a 400, or with an error after a stream
had begun, whose text quotes the request's hosted MCP server; the server's
password, key, header and token were invented. The cases are the first call,
a call that fails after it started, the call of a sub-agent run as a tool,
a tool that calls a provider itself, a tool that catches its sub-agent's
refusal and returns the text, and the conversation's next turn, which repeats
a tool's answer. Each is one trace, reduced to what the
receiver reads of a span: no resource, no stack trace, ids numbered, times
counted from the run's start. `test_otlp_genai_credentials.py` sends them to
a running stack, and the mapping's unit tests read them too.

The harness needs two venvs of its own, since Google ADK needs an older
OpenTelemetry SDK than the rest. Each has a list of the packages it uses
(`requirements-genai*.txt`) and a constraints file pinning every package
the current recordings were made with (`constraints-genai*.txt`); an older
recording's versions are in its manifests. Keep the venvs on a Linux
filesystem; imports from `/mnt/c` are slow:

```
uv venv --python 3.12 ~/.cache/fd-genai-capture-venv
uv pip install --python ~/.cache/fd-genai-capture-venv/bin/python \
  -r tests/otlp/requirements-genai.txt -c tests/otlp/constraints-genai.txt
uv venv --python 3.12 ~/.cache/fd-genai-capture-adk-venv
uv pip install --python ~/.cache/fd-genai-capture-adk-venv/bin/python \
  -r tests/otlp/requirements-genai-adk.txt -c tests/otlp/constraints-genai-adk.txt
~/.cache/fd-genai-capture-venv/bin/python tests/otlp/record_genai.py
```

The runners read `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and
`GEMINI_API_KEY` from the environment.

To record newer versions, set the pins of the two requirements files,
build the venvs without the constraints and with
`--exclude-newer <the day two weeks ago>`, because the packages run with
your provider keys, and write `uv pip freeze` of each into its constraints
file. `FD_GENAI_PYTHON` and `FD_GENAI_ADK_PYTHON` name venvs elsewhere.

| Scenario | What it exercises |
|---|---|
| `tool-protobuf` | one agent run: a model call that asks for `get_weather`, the tool call, a final model call; content capture on |
| `tool-json` | the same over `http/json` (Pydantic AI, OpenAI Agents) |
| `stream-protobuf` | the tool run with its answers streamed: Pydantic AI `run_stream`, Google ADK `StreamingMode.SSE` |
| `gemini-protobuf` | the tool run on a Gemini model told to think, so that its answers have thinking tokens: Pydantic AI's `GoogleModel`, Strands' `GeminiModel`, Google ADK's own Gemini support |
| `tool-latest-json` | Strands under `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental`, over `http/json` |
| `tool-no-content-protobuf` | the tool run with content capture off by the framework's switch (Pydantic AI `include_content=False`; `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false` for OpenAI Agents; for Google ADK that and ADK's own `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false` together, so its recording does not isolate the OTel switch) |
| `tool-redacted-protobuf` | Strands, which has no off switch, with every content attribute redacted (`gen_ai_unredacted_attributes=`) |
| `tool-error-protobuf` | a tool that raises `ValueError` (it ends the run in Pydantic AI and Google ADK; Strands and the OpenAI Agents SDK hand the error to the model) |
| `two-tools-protobuf` | Google ADK: two tools in one turn, `get_weather` and `find_order`, which answers with an error; ADK reports the failure and hands the answer to the model, so the run goes on |
| `two-tools-span-content-protobuf` | the same with `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=SPAN_AND_EVENT`, which puts a tool's arguments and result on its own span too |
| `subagent-protobuf` | an agent whose tool runs a second agent (agent as a tool), which calls `get_weather` |
| `handoff-protobuf` | a triage agent that hands the conversation to a second agent (OpenAI Agents `handoffs`, Google ADK `transfer_to_agent`) |
| `cache-protobuf`, `cache-no-content-protobuf` | two calls with the same long instructions, the second reading their prefix from the provider's prompt cache: Pydantic AI with `anthropic_cache_instructions`, the OpenAI-backed frameworks by OpenAI's automatic caching (the OpenAI Agents SDK with a `prompt_cache_key`); content off except in Strands, which has no off switch |
| `model-error-protobuf`, `model-error-json` | a run on a model the provider does not have: the provider refuses the call with a 404 (Google ADK over protobuf only) |

Google ADK is recorded over `http/protobuf` only: its own OpenTelemetry
setup builds no other exporter. `GENAI_COMPARISON.md` compares what the
four frameworks send, span kind by span kind, and whether one normalizer
can map them.

### What changed in the frameworks' current versions

From `tests/otlp/compare_recordings.py`; `GENAI_COMPARISON.md` has the
details. No scenario lost an attribute, a span or a metric.

| Framework | Versions | New |
|---|---|---|
| Pydantic AI | 2.64.0 to 2.81.0 | on `chat`: `pydantic_ai.provider.request_id` when the call failed, and the prompt cache's requested and applied breakpoints when caching; `pydantic_ai.root_conversation_id` on a sub-agent's spans |
| Strands Agents | 1.63.0 to 1.69.0 | nothing |
| OpenAI Agents SDK | 0.24.0 to 0.27.0, with the same instrumentation | nothing |
| Google ADK | 2.13.0 to 2.16.1 | `gen_ai.response.model` on model calls, `error.type` on every span that ends in an error, `gcp.vertex.agent.invocation_id` on `invoke_workflow`, eight metrics |

## GitHub Copilot CLI

`copilot-<version>/` is recorded by `tests/agents/record_copilot.py`: the
real CLI in the agent sandbox (`tests/agents/README.md`), with the variables
a run without Flightdeck's binary would set (`OTEL_EXPORTER_OTLP_ENDPOINT`,
`OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_RESOURCE_ATTRIBUTES`), and
`record_hook.py` registered for all fifteen of its hook events.

```
npm install --prefix ~/.cache/fd-copilot --ignore-scripts @github/copilot-linux-x64@<version>
python tests/agents/record_copilot.py --copilot ~/.cache/fd-copilot/node_modules/@github/copilot-linux-x64/copilot
```

No GitHub sign-in and no Copilot plan: the model is one's own provider's.
The scenarios marked P make two short calls with `ANTHROPIC_API_KEY`
(`claude-haiku-4-5`) or `OPENAI_API_KEY` (`gpt-5.4-mini`); the others run
against `tests/agents/stub_model.py`, and `--stub-only` records just those.
Without names the command also records the scenarios that show the log
Copilot writes of a session (`tests/fixtures/agents/README.md`).

| Scenario | Versions | What it exercises |
|---|---|---|
| `tool-json` | 1.0.129 P | two model calls with a shell command between them, content on |
| `tool-no-content-protobuf` | 1.0.129 P | the same without content, over protobuf, and with Copilot not offline. The other scenarios set `COPILOT_OFFLINE=true`, which does not stop the export to a loopback address |
| `mcp-json` | 1.0.116, 1.0.129 | an MCP call, and one that a hook refuses |
| `mcp-no-content-json` | 1.0.129 | an MCP call without content: `gen_ai.tool.name` is `sha256(server)/sha256(tool)` |
| `subagents-nested-json` | 1.0.129 | a sub-agent that starts another |
| `terminal-two-prompts-json` | 1.0.129 | a terminal session: two prompts, `/compact`, a third |
| `auth-error-json` | 1.0.129 | a key refused with HTTP 401, tried three times |

What they show:

- Plain `http://` works, without a certificate, in JSON and in protobuf.
  Traces and metrics are sent, never logs. The scope and the service are
  `github.copilot` and `github-copilot`.
- Copilot leaves `host.name` of `OTEL_RESOURCE_ATTRIBUTES` out of its
  resource and keeps every other key. The same list in the header
  `X-Flightdeck-Attributes`, percent-encoded in `OTEL_EXPORTER_OTLP_HEADERS`,
  arrives whole.
- One trace for each prompt; `gen_ai.conversation.id` is the session's id in
  all of them, a sub-agent's spans included. A compaction's call is a `chat`
  span in a trace of its own, below no `invoke_agent`.
- The cache attribute is `gen_ai.usage.cache_write.input_tokens`, not
  `cache_creation`. The input includes both cache counts, and the output the
  reasoning.
- `chat` spans add up to the usage in the session log; an `invoke_agent`
  repeats the totals of its own calls.
- More than a hundred `session.timing.*` spans come with every session, and
  `session.provisioning` and `session.mcp_startup_wait` in traces of their
  own. No span marks the end of a session.
- Every hook event leaves two span events on the `invoke_agent` span.

A manifest has beside the usual keys `provider`, `offline`, `config` (the
hook file), `runs`, and `tokens`: per session, the sum of the usage records
in Copilot's log and what Copilot itself printed there at its end. Each hook
has `watched`, the number of log records on the disk when it started.

Not recorded: a signed-in Copilot (AI credits, `initiator` and model names of
GitHub's own models, the built-in GitHub MCP server), VS Code and the Copilot
app, macOS and Windows.

## Scrubbing

Identity and account attributes hold placeholders: Claude Code's
`user.email`, `user.account_uuid`, `user.account_id`, `user.id` and
`organization.id`, `host.name`, `host.id`, and the `anthropic.organization.id` and
`anthropic.workspace.id` the Anthropic Python SDK records on its own
spans. The placeholder goes by key, whoever sent it: Google ADK's
content log records carry `user.id` too (the runner's `user`), which
reads as Claude Code's 64-zero placeholder. Records that describe the
recording machine (managed settings, bundled plugins, the user's
claude.ai connectors) are dropped. In a Codex recording, OpenAI's
request, response and message ids are replaced by numbers (equal ids
stay equal), and Cloudflare's ray ids, which name the nearest data
centre, by zeros. In a Gemini CLI recording, `process.owner`,
`installation.id` and `os_release` hold placeholders, and Google's ids of its
answers are replaced by numbers in the same way. In a Copilot recording,
Anthropic's ids of requests and answers are too. In the frameworks' current
recordings every provider's are, and `[opaque]` stands for a thought's
signature.

A coding agent's texts follow the
[rule](../agents/README.md#what-the-texts-may-say) of both trees. The
frameworks' recordings are not reduced: the program is ours, and
`recorded_words.py` lists what else they hold. In Copilot's,
`[dropped by the recorder]` stands for its system prompt and its descriptions
of tools and sub-agents, and for a real model's words: its reasoning and its
tool arguments, in the spans and in the hooks' payloads, but not the answer the
prompt asks for.
Three texts of Copilot's own that a model reads are kept, because a reader of
the export has to recognise them around a prompt or a tool result:
`<current_datetime>...</current_datetime>` before each prompt
(`gen_ai.input.messages`, and `transformedPrompt` in the hooks' payloads),
`<shellId: 0 completed with exit code 0>` in the result of a shell command, and
`Denied by preToolUse hook: ` before the reason of a hook that refused a tool.

Codex's own session, turn and call ids are kept: they join the files. Machine
paths are replaced by `/home/user` stand-ins: the scenario's working directory, the
repository's checkouts and the home directory, each also in the dashed form
Claude Code names a project directory by.

A recorder refuses to write a scenario that still holds the value of a
credential in its environment, the machine's host name or the user name
running it (as a whole word, in any case), or anything the checks in
`tests/otlp/fixture_checks.py` find. `tests/integration/test_otlp_fixtures.py`
runs those checks over the committed files, protobuf and hook payloads
included:
- no other email address
- no home directory, plain, dashed or `~name/`
- no machine path (`/mnt/`, `/Users/`, `C:\`, `/root/`, `/var/folders/`)
- no string shaped like a credential or account id: provider API keys,
  OpenAI organization and project ids, AWS access key ids, Google OAuth
  tokens, GitHub tokens and Flightdeck tokens, in string and bytes values
  alike
- no request id of OpenAI's, no Cloudflare ray id and no response id of
  Google's
- no number of a Google Cloud project
- no command line in `process.command_args` but one the manifest states
- a complete manifest for a coding agent (`tests/fixtures/agents/README.md`)

It also checks that each file decodes as the export of the signal its
manifest names, down to the field types of its records.
`tests/integration/test_otlp_recorder.py` tests the recorder's cleaning
and refusals. `tests/integration/test_genai_recorder.py` checks that the
pinned version of each framework is recorded in every scenario, and that
its model calls count the tokens the provider counted.
