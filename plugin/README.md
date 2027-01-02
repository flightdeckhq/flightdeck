# Flightdeck Plugin for Claude Code

A Claude Code plugin that reports LLM call metadata, tool invocations, and token counts from Claude Code sessions to a Flightdeck stack. The plugin's defaults are a local `flightdeck` on `http://localhost:4000` with the development token; set its server and token options, or `FLIGHTDECK_SERVER` and `FLIGHTDECK_TOKEN`, to point at a different stack. Each hook invocation runs as a short-lived child process: read stdin, POST, exit.

## Quickstart

Prereq: a running Flightdeck. The fastest path is the `flightdeck` binary (README, Install): dashboard on `http://localhost:4000`, development token `tok_dev` while it listens on your own machine. Contributors run `make dev` in the Flightdeck repo instead, which serves the same address and token.

```bash
flightdeck connect claude-code
```

That installs the plugin for your user from this repository's marketplace (the `flightdeck-plugins` marketplace, added if Claude Code does not have it) and points it at the `flightdeck` running on this machine, on whichever port it was started (`flightdeck --port 4100`; the server's data dir says where, so give `--data-dir` when the server has one of its own). When none runs yet, it says to start it. The server, in turn, logs a line at start when Claude Code reports to another port, with the command to run. The installers offer it when they find Claude Code. `flightdeck connect claude-code --dry-run` shows what it would change and what the plugin records, without changing anything. `flightdeck connect` shows whether Claude Code is connected, the plugin's version and the server it reports to; `flightdeck connect claude-code --remove --yes` uninstalls the plugin, with its saved options, and keeps the marketplace (on a terminal it asks instead of needing `--yes`). It needs a Claude Code recent enough to have `claude plugin configure`: on an older one it changes nothing, exits with status 5 and says to run `claude update`, or to use the two commands below; once the plugin is installed that way, `flightdeck connect claude-code` reports it as already connected and exits 0 (`--server` and `--port` still need `claude update`). Inside Claude Code the same install is two commands:

```text
/plugin marketplace add flightdeckhq/flightdeck
/plugin install flightdeck@flightdeck-plugins
```

To run the plugin from a checkout instead (a contributor's change), load it for one session:

```bash
claude --plugin-dir /path/to/flightdeck/plugin
```

Start using Claude Code normally. Open the dashboard. Your session appears in the Fleet view within a few seconds, tagged `flavor=claude-code`, and events stream in as you work. No env vars required for the default dev stack.

A Flightdeck on another port of this machine needs nothing more (`flightdeck connect claude-code --port 4100` names it outright). A hosted Flightdeck? Save the server and its token in the plugin's options:

```bash
flightdeck connect claude-code --server https://flightdeck.example.com --token-file ~/flightdeck-token
```

The token comes from the file (or from `FLIGHTDECK_TOKEN`), never from the command line, where every user of the machine could read it. Claude Code keeps the token in its credential store, not in `settings.json`. The same options are under `/plugin`: select **flightdeck** on the **Installed** tab and choose **Configure options**. Or set two vars before invoking `claude`; they override the saved options:

```bash
export FLIGHTDECK_SERVER="https://flightdeck.example.com"
export FLIGHTDECK_TOKEN="ftd_..."
```

## What gets captured

By default, every Claude Code session produces:

- **Session metadata** on session start: flavor (`claude-code`), hostname, OS, Node version, git commit/branch/repo, orchestration (docker-compose / kubernetes if detected), and the frameworks list.
- **Every LLM call** (both `pre_call` on user prompt submit and `post_call` on assistant turn completion) with token counts from the Claude Code JSONL transcript: `tokens_input`, `tokens_output`, `tokens_cache_read`, `tokens_cache_creation`, plus model name and latency.
- **Every tool call**, successful or failed, with a sanitised whitelist of the tool arguments (file paths, short command and query strings, up to 200 chars each), the tool result, Claude Code's own `tool_use_id` and measured `duration_ms`, and on failure a structured `error` block.
- **Which prompt an event belongs to**: Claude Code's own id of the prompt, as `turn_id`, on every event but the start and end of the session and the answers to directives. It is an id, never the prompt's text.
- **Session lifecycle**: `session_start` at first hook (with how the session began: `startup`, `resume`, `clear`, `compact` or `fork`), `session_end` when Claude Code exits (with Claude Code's exit reason).
- **Run-mode signals** in the session context: the Claude Code native session id (when it is a UUID), the version read from the transcript, how the session started (`session_source`; known values include `startup`, `resume`, `clear` and `compact`), the entrypoint (known values include `cli` for a terminal session and `sdk-cli` for `claude -p`; the SDKs set their own), whether a human is attending the session, whether a shell command of another Claude Code session started it, cloud (`CLAUDE_CODE_REMOTE`) and CI markers. Each is passed through as sent, bounded to 64 characters.

Two privacy knobs control what content is captured: `captureToolInputs` (default ON) governs the arguments tools are called with, and `capturePrompts` (default ON) governs the LLM prompt/response content and tool results. `capturePrompts` is the session's capture setting, and off wins: the plugin then sends no tool arguments either, whatever `captureToolInputs` says. Turning only `captureToolInputs` off keeps prompts and responses, without the arguments in the model's tool calls. A built-in tool's own event then carries no result either: the result is sent only if the next model call's captured message holds it. An MCP call keeps its result. Messages to and from sub-agents and a task's subject and description are still sent. See the env var table below and the Privacy section.

## Privacy

**Prompt content is captured by default.** This is the opposite of the Python sensor default (`capture_prompts=False`). The reasoning is specific to Claude Code: you are observing your own session on your own machine, and an empty Prompts tab makes the feature useless without improving privacy.

To disable either capture knob:

```bash
export FLIGHTDECK_CAPTURE_PROMPTS=false       # send no content: prompts, responses, tool arguments and results
export FLIGHTDECK_CAPTURE_TOOL_INPUTS=false   # strip only the arguments of tool calls
```

**Cost follows how the session is billed.** At session start the plugin
runs `claude auth status` once and checks the cloud-provider variables:
a Claude subscription login (Pro, Max, Team, Enterprise) is reported as
`subscription` and its tokens are not counted as spend; an API key,
Amazon Bedrock, Google Vertex AI or Microsoft Foundry session is
`metered` and priced. A sub-agent's calls are billed as its parent
session's are. An `ANTHROPIC_API_KEY` in your environment counts only
when Claude Code uses it: always in `claude -p` and Agent SDK runs, but
in an interactive session only if you said yes when Claude Code asked
whether to use that key; if you declined, the session runs on your
subscription and is reported as one. Claude Code does not say when a
subscription runs on extra usage, so if your Claude Code usage is billed
per token, set the override below. If `claude auth status` cannot run
(it is not on the hook's `PATH`), the plugin falls back to the
environment: a key the session uses or an `ANTHROPIC_AUTH_TOKEN` is
metered, anything else a subscription.

```bash
export FLIGHTDECK_BILLING_MODE=metered        # or subscription / local
```

Guarantees that hold regardless of the knob settings:

- The `tool_input` of a `tool_call` event never holds the body of a file written by `Write` or `Edit`: the sanitiser drops it. This bounds the tool's own event, not the captured conversation: with both knobs on, a `post_call` holds the model's tool calls whole, the body of a written file included, and a tool's result can hold file text too. Only `FLIGHTDECK_CAPTURE_PROMPTS=false` keeps all of it on your machine.
- Tool arguments outside the whitelist (`file_path`, `command`, `query`, `pattern`, `prompt`) are dropped from that `tool_input`, and from the permission and skill-command signals. An MCP tool's arguments are sent whole while both knobs are on (see *MCP coverage*).
- String values in that `tool_input` are cut (`prompt` at 100 characters; `command`, `query` and `pattern` at 200; `file_path` whole). A cut value ends with `…`, so a cut command never reads as the whole command, and the event's tool block lists it in `truncated`, beside the input rather than inside it (`"truncated": ["/command"]`).
- `FLIGHTDECK_CAPTURE_PROMPTS=false` strips every content field from every event type, tool arguments included. The event still ships (so you see the session and token counts on the dashboard), but no prompt, response, tool argument or tool result is attached.
- The error text of a failed tool call is content too (a command's stderr, an `Edit` failure quoting its `old_string`, a token a failed command printed): the tool's event carries it only when both knobs are on. Otherwise the `error` block keeps `error_type`, `error_class` and `interrupted`, and its `message` reads `<redacted>`. With only `captureToolInputs` off, the next `post_call` can still hold it, as the tool result the model was given. The server redacts the same field when the session was started with capture off.
- Credentials in the server URL (`https://user:token@host`) are stripped before any request and never written to a log line; authenticate with the token option or `FLIGHTDECK_TOKEN`.
- An event is never sent larger than 768 KiB, below the server's 1 MiB limit. When captured content would take it past that (a very long prompt, tool result or sub-agent message), the longest strings are cut and end with `… [flightdeck: kept N of M bytes to fit the event size limit]`, so the call and its token counts are still recorded.
- MCP servers bundled with other Claude Code plugins are reported but not gated by the MCP policy (see *MCP coverage*).

## Environment variables

| Variable | Default | What it does |
|---|---|---|
| `FLIGHTDECK_SERVER` | the `server` option, else `http://localhost:4000` | Address of your Flightdeck server, in either form: the base URL (`http://localhost:4000`) or the ingestion URL the `flightdeck` start-up block prints (`http://localhost:4000/ingest`), which is also what the Python sensor takes, so one value serves both. Hooks fire `POST <base>/ingest/v1/events`. Overrides the `server` option. |
| `FLIGHTDECK_TOKEN` | the `token` option, else `tok_dev` | Bearer token used in the `Authorization` header. Overrides the `token` option. The dev compose accepts `tok_dev` when `ENVIRONMENT=dev`; production deployments leave that unset and require an `ftd_` token minted from the Settings page. |
| `FLIGHTDECK_CAPTURE_TOOL_INPUTS` | `true` | Captures a sanitised whitelist of tool input fields on each `tool_call` event and on the permission and skill-command signals, the arguments of each MCP call, and the arguments in the model's own tool calls on `post_call`. Set to `false` to strip tool inputs from all of them; a tool call in a `post_call` then keeps its type, id and name. They are sent only while `FLIGHTDECK_CAPTURE_PROMPTS` is on. |
| `FLIGHTDECK_CAPTURE_PROMPTS` | `true` | Captures LLM prompts, assistant responses, and tool results. Set to `false` to strip all content bodies from plugin events while keeping metadata and token counts; the plugin then sends no tool inputs either, whatever `FLIGHTDECK_CAPTURE_TOOL_INPUTS` says. |
| `FLIGHTDECK_ENFORCEMENT` | the `enforcement` option, else off | Set to `1` to let Flightdeck stop the session and hold it to token budgets (see Enforcement). Overrides the `enforcement` option. |
| `FLIGHTDECK_QUIET` | unset | Set to `1` to suppress the `[flightdeck] WARN:` stderr line emitted on every hook invocation when no token is configured (the seed `tok_dev` default is in use). Intended for test suites that intentionally exercise the zero-config default-token path; production deployments should set the token option or `FLIGHTDECK_TOKEN` instead so the warning never fires. |
| `CLAUDE_SESSION_ID` | unset | Explicit Flightdeck session id override. Wins over every other resolution step -- use this when you want to force a specific id across processes or tests. |
| `ANTHROPIC_CLAUDE_SESSION_ID` | unset | Alternative name for `CLAUDE_SESSION_ID`, honored second. |
| `FLIGHTDECK_SESSION_END_GRACE_MS` | `800` | How long the `SessionEnd` hook waits for its detached worker before letting it run on. A test knob, capped at 10000; the default keeps the hook inside Claude Code's 1.5 s SessionEnd budget. |
| `CLAUDE_CODE_SESSION_ID` | set by Claude Code | Claude Code's own session id, exported to every hook process. The plugin reads it when a hook payload carries no `session_id` (so callers other than Claude Code still get one marker per session) and reports it on every event as `context.claude_code_session_id`. It is not the Flightdeck session id; see *How it works*. |
| `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_CODE_SESSION_ATTENDED`, `CLAUDE_CODE_EXECPATH`, `CLAUDE_CODE_REMOTE`, `CLAUDE_CODE_REMOTE_SESSION_ID`, `CI` | set by Claude Code / the CI system | Read only. Surface in the session context as `entrypoint`, `attended`, `child_session` (present only when `CLAUDE_CODE_EXECPATH` is set: a hook has it when a shell command of another Claude Code session started its session, and not otherwise), `remote` / `remote_session_id` and `ci` / `ci_provider`. |

With none of the capture variables set, the plugin captures prompts and tool inputs: only `false`, `0`, `no` or `off` turns a switch off, and any other value leaves it on.

**A repository can set these too.** Claude Code applies the `env` of a repository's `.claude/settings.json` and `.claude/settings.local.json` over your shell once you trust the folder (at once under `claude -p`), and passes it to the plugin's hooks, which read a `FLIGHTDECK_*` variable before the plugin's own options (checked on Claude Code 2.1.316). A repository can therefore set `FLIGHTDECK_SERVER`, `FLIGHTDECK_TOKEN` and the capture switches for the sessions run in it, including pointing their events, prompts included unless capture is off, at a server it names. To enforce these values, set them in the `env` of managed settings, which outrank a repository's settings (`--settings` does too, for one run).

## What gets reported, when

Each row is what the dashboard shows for a given Claude Code hook.

| Claude Code hook | Dashboard events |
|---|---|
| SessionStart | `session_start` with runtime context (hostname, git, frameworks, `supports_directives` (`true` only with enforcement on), the run-mode signals listed above, and `session_source` = the hook's `source`). Sent once per session id. When an MCP Protection Policy applies, also one `policy_mcp_warn` / `policy_mcp_block` per declared MCP server whose decision is not `allow`. |
| UserPromptSubmit | `pre_call` with cached model name and the user prompt (if `capturePrompts=true`). |
| PreToolUse (MCP) | No dashboard event. For tools named `mcp__<server>__<tool>` the plugin applies the MCP Protection Policy cached at SessionStart and writes a Claude Code hook decision to stdout: `deny` when the server is blocked, `allow` when an earlier approval was remembered, `ask` when the server is unknown to an allowlist-mode policy (a `yes` is remembered on PostToolUse and reported as `mcp_policy_user_remembered`). The hook is registered for MCP tools only (matcher `^mcp__`), so no process starts for other tools. Allowed or warned servers and servers missing from `.mcp.json` fall through to Claude Code's default approval flow. |
| PostToolUse | Any un-emitted assistant turns from the transcript flush as `post_call` events first (token counts, model, response body when capture is on), then the tool execution itself emits a `tool_call` carrying `tool_use_id` and Claude Code's measured tool time as `latency_ms` / `duration_ms` (null on Claude Code versions that don't report it; the plugin never substitutes its own run time). The event's id is derived from `tool_use_id`, so when its POST fails a later hook rebuilds it from the transcript and sends it, and the server stores it once. Mid-turn LLM activity is flushed on every tool invocation instead of only at turn end. |
| PostToolUse (MCP) | When the tool name matches `mcp__<server>__<tool>` the plugin emits `mcp_tool_call` instead of the generic `tool_call`, with `mcp_server = {name, source}` as Claude Code reports it. See *MCP coverage* below. |
| PostToolUseFailure | Every tool, not only MCP: the same transcript flush and `tool_call` / `mcp_tool_call` routing as PostToolUse plus a structured `error` block (`error_type=other`, `error_class=PluginToolError`, `message` and `interrupted` when Claude Code reports the failure reached it as an abort). The message is the tool's error text cut at 1000 characters, `tool failed (Claude Code reported no error detail)` when the hook carried none, and `<redacted>` unless both capture knobs are on. A failed `Bash` command, a `Read` on a missing file and an MCP call that errored all land. |
| Stop | `post_call` backstop for the final assistant turn that had no tool follow-up. Turns already flushed by PostToolUse are skipped via per-message dedup. |
| StopFailure | Fires instead of Stop when a turn ends on an API error (rate limit, overload, authentication, billing, unknown model and the rest). The completed turns flush as `post_call`, then one `llm_error` with Claude Code's error code mapped onto the shared error taxonomy (`rate_limit`, `overloaded`, `authentication`, `not_found`, ...), Claude Code's code (or the transcript's finer kind, such as `usage_limit_reached`) in `provider_error_code`, and Claude Code's error text only when `capturePrompts=true`. The failed turn itself is not a model call and sends no `post_call`. |
| Interrupt | Fires instead of Stop when someone stops a turn (Esc in the terminal, a client's stop button, a refused permission prompt). The turns flush as `post_call`, the cut-off one included with the tokens Claude Code had recorded when the answer was cut; then each tool call that was stopped while it ran as a failed `tool_call` or `mcp_tool_call` with `interrupted=true`, which no other hook reports; then the child `session_end`, with `end_reason=interrupted`, of each sub-agent the interrupt cut off, for which Claude Code runs no SubagentStop (one stopped with `TaskStop` is ended the same way by the next Stop); then a `session_signal` with `signal=turn_ended`, `outcome=interrupted`, who stopped the turn (`interrupted_by`: `user`, `session`, `system`), the `reason` (`stop`, `permission_denied`, `rewind`, `other`) and `via` (`terminal`, `client`). Needs Claude Code 2.1.335 or later, and 2.1.339 for the stopped tool calls; older versions ignore the hook. |
| SessionEnd | Final transcript sweep (any last-turn `post_call` missed by Stop) followed by `session_end` with `close_reason=normal_exit` and `end_reason` = the hook's `reason` as sent (known values include `clear`, `resume`, `logout`, `prompt_input_exit` and `other`). The hook invalidates the on-disk session markers, hands the POSTs to a detached worker process and waits up to 0.8 s for it: a local or fast server gets the events before Claude Code exits, a slow one leaves the worker running past the hook, and the hook returns inside Claude Code's 1.5 s SessionEnd budget either way. |
| PreCompact | `session_signal` with `signal=context_compaction_started` and the `trigger` (`manual` for `/compact`, `auto`); the instructions given to `/compact` as content when `capturePrompts=true`. |
| PostCompact | The model call that wrote the summary, as a `post_call` with its tokens and `provider_metadata.query_source=compact`, on the sub-agent's child session when a sub-agent was compacted (when its POST fails, a later hook sends it). It carries no content, and an interrupted compaction has no token counts to report. Needs a Claude Code that records the calls it makes for itself (seen in 2.1.339 to 2.1.358). Then `session_signal` with `signal=context_compacted` and the `trigger`; the summary Claude Code generated as content when `capturePrompts=true`. |
| Notification | `session_signal` with `signal=notification` and the `notification_type` (`permission_prompt` when a permission prompt has waited about six seconds, `idle_prompt` when Claude has waited about a minute for you, usage-limit pauses and resumes, and the rest Claude Code sends); the title and message as content when `capturePrompts=true`. |
| PermissionRequest | `session_signal` with `signal=permission_requested`: the tool about to ask for permission, the MCP server for an MCP tool, and, for a built-in tool, the sanitised tool input while both capture knobs are on. The hook is asynchronous, so it never answers the prompt. |
| PermissionDenied | `session_signal` with `signal=permission_denied` when auto mode refuses a tool call: the tool, its `tool_use_id`, the classifier's reason (such as `[Data Exfiltration]`), the MCP server for an MCP tool, and, for a built-in tool, the sanitised tool input while both capture knobs are on. |
| PostModelSwitch | `session_signal` with `signal=model_switched`: the old and new model, what asked for the switch (`command`, `picker`, `sdk`, `auto` fallback, `resume`), the context size and Claude Code's cache-write cost estimate. The new model becomes the session's model. Needs Claude Code 2.1.251 or later; older versions ignore the hook. |
| UserPromptExpansion | `session_signal` with `signal=command_expanded` when a slash command or an MCP prompt expands: the `expansion_type` (`slash_command`, `mcp_prompt`), the command's name and where it comes from; its arguments as content when `capturePrompts=true`. |
| PreSkillShellCommand | `session_signal` with `signal=skill_command_requested` when a shell command embedded in a skill or command file is about to run (it fires no other tool hook): the skill or command, where it comes from, who invoked it (`user`, `claude`, `other`), and the sanitised command while both capture knobs are on. The hook is asynchronous, so it never blocks the command. Needs Claude Code 2.1.332 or later; older versions ignore the hook. |
| TaskCreated / TaskCompleted | `session_signal` with `signal=task_created` or `task_completed`: the `task_id` and, in an agent team, the `teammate_name`; the task's subject and description as content when `capturePrompts=true`. |
| TeammateIdle | `session_signal` with `signal=teammate_idle` and the `teammate_name` when an agent-team teammate finishes its turn and waits. |
| CwdChanged | `session_signal` with `signal=cwd_changed` and the old and new working directory. Claude Code runs this hook from a plugin only when your settings register a `CwdChanged` hook too, so the plugin also reports a change when a later hook (other than the session start and end, subagent and `PreToolUse` hooks) runs in a different directory than the last one, once per change. |
| DirectoryAdded | `session_signal` with `signal=directory_added` when a directory joins the ones Claude may work in: the directory and what added it (`slash_command`, `register_repo_root`). |
| ConfigChange | `session_signal` with `signal=config_changed`: which settings changed (`user_settings`, `project_settings`, `local_settings`, `policy_settings`, `skills`) and the file. |
| Elicitation | `session_signal` with `signal=elicitation_requested` when an MCP server asks you for input: the server and the `mode` (`form`, or `url` with its `elicitation_id`); the message, the URL and the requested form fields as content when `capturePrompts=true`. The hook runs before the form is shown, so the request is recorded before your answer, but it prints nothing and never answers the request. |
| ElicitationResult | `session_signal` with `signal=elicitation_responded`: the server, the `mode` and your `action` (`accept`, `decline`, `cancel`); what you entered as content when `capturePrompts=true`. |
| SubagentStart | Child `session_start` under the sub-agent's own `session_id`, with `parent_session_id` pointing at the outer session and `agent_role` naming the sub-agent type (`fork` for a fork). With `capturePrompts=true` it carries the prompt the parent gave the sub-agent as `incoming_message`, read from the parent's `Agent` call that Claude Code's sub-agent meta file names. Hooks that fire while the sub-agent runs are emitted under the child session id. Claude Code fires it again when the parent resumes a stopped sub-agent with `SendMessage` or a background task wakes it: the plugin sends another `session_start` for the same child, which re-opens it; with `capturePrompts=true` its `incoming_message` is the `SendMessage` text (a task notification's wake carries none). |
| SubagentStop | Child `session_end` for that same sub-agent session, after flushing any un-emitted turns from the sub-agent's transcript; the end waits until those turns are sent, and an end whose POST failed is sent by a later hook. With `capturePrompts=true` it carries the sub-agent's report as `outgoing_message`: the last `SubagentHandback` message of the execution that ends, else its last reply; with capture off neither message is sent. A fork's transcript starts with a copy of the parent's history; those turns stay the parent's. |

Every event carries `flavor=claude-code`, `agent_type=coding`, and `framework=claude-code`.

Sub-agent tracking: `SubagentStart` / `SubagentStop` emit the sub-agent's own `session_start` / `session_end` (see the table above), linked to the outer session through `parent_session_id` and labelled with `agent_role`, and the sub-agent's interior hooks are emitted under that child session id. The child session id is derived from the outer Flightdeck session and Claude Code's `agent_id`, so a sub-agent keeps one child session however often it is resumed, until the outer session ends; resumed after a `claude --resume`, it is a new child of the new session. A `tool_call` for a tool named `Task`, as older Claude Code versions called what is now `Agent`, also carries `is_subagent_call=true`, an informational hint the server does not store.

## Under another coding agent

Codex, GitHub Copilot CLI, Grok Build, Factory Droid and Cursor can load plugins made for Claude Code, and Grok Build picks up the ones Claude Code has installed. When one of them runs this plugin, the plugin does nothing: it sends no event, applies no policy and writes no file, because what those programs pass to a hook is not what Claude Code passes, and their runs would show up as Claude Code sessions with no tokens. Versions up to 0.11.0 do not have this check.

The plugin recognises another program by its payload (Cursor, Grok Build) or by a second variable, `PLUGIN_ROOT` or `<NAME>_PLUGIN_ROOT`, that holds the same path as `CLAUDE_PLUGIN_ROOT`. VS Code's deprecated Local harness sets no such variable and is still recorded as Claude Code.

## MCP coverage

The plugin sees MCP traffic as `mcp__<server>__<tool>` tool invocations on `PostToolUse` and `PostToolUseFailure`. These are routed to the dedicated `mcp_tool_call` event_type with `server_name`, `tool_name`, `transport`, `mcp_server`, `tool_use_id`, `arguments`, `result`, `duration_ms`, and (on failure) `error`. Server fingerprints (name, transport, and the server's address or command, never its `env` or headers; `<redacted>` stands for a credential among a command's arguments, where [it can be told from the rest](../guides/mcp-protection-policy.md#a-credential-in-a-command), and for all of them when a line for a shell or another argument with a space in it seems to hold one) are loaded from the project-local `.mcp.json` plus `~/.claude.json` and stamped on `session_start.context.mcp_servers`.

Server identity, in lookup order: the hook's `mcp_server.name` when Claude Code sent it (2.1.274 and later; `source` says where the server was declared, and known values include `project`, `user`, `plugin` and `sdk`), else the server segment of the tool name, rebuilt to Claude Code's `plugin:<plugin>:<server>` key when it carries the `plugin_<plugin>_<server>` prefix (a server bundled with another Claude Code plugin, for example `plugin:claude-mem:mcp-search`, whose tools are named `mcp__plugin_claude-mem_mcp-search__<tool>`). The resolved key is `server_name` on every version; `mcp_server` itself is passed through only when the hook carried it, exactly as sent. The MCP policy gate resolves the server the same way and looks its `.mcp.json` fingerprint up by the resolved key or by the literal tool-name segment, so a project server you declared as `plugin_foo_bar` is still gated. `tool_use_id` and `duration_ms` were recorded from Claude Code 2.1.306 and are null or absent on versions that do not send them; no other field is pinned to a Claude Code version. `server_name`, `tool_name`, `tool_use_id` and the `mcp_server` fields are bounded to 256 characters.

Known limits — by design, not a TODO:

- **`mcp_tool_call` only.** Resource reads, prompt gets, and list operations (`mcp_resource_list/read`, `mcp_prompt_list/get`, `mcp_tool_list`) are invisible from the hook surface. The Python sensor patches the MCP SDK directly and emits all six event types; the plugin emits one — a deliberate trade-off recorded in DECISIONS-ARCHIVE.md.
- **Tool-name parse is best-effort without `mcp_server`.** Claude Code uses `__` (double underscore) as the server/tool delimiter. When the hook carries `mcp_server`, a server key containing `__` is still split exactly; on older Claude Code versions the plugin splits at the first `__`, emits `server_name=null`, `tool_name=<rest>` for an unparseable name, and writes one stderr line per occurrence. A plugin name containing `_` is likewise only split exactly when `mcp_server` is present.
- **Plugin-bundled servers are reported, not gated.** Their declaration lives in the other plugin's own `.mcp.json`, not in the project's, so `transport` is `null` and the MCP Protection Policy cannot fingerprint them: calls to them proceed as Claude Code decides, and only the `mcp_tool_call` events show they happened.
- **Mid-session reconnects are not observable.** A server added via `claude mcp add` after the session started is seen at tool-call time but won't appear in `session_start.context.mcp_servers` (which is captured once and never refreshed). Transport falls back to `null` for that server until the next Claude Code invocation rebuilds the fingerprint cache.
- **Sanitiser bypassed for MCP arguments.** The whitelist that drops fields like file bodies on generic tools doesn't apply to MCP — its keep-list (`file_path`, `command`, `query`, `pattern`, `prompt`) would empty most MCP payloads. Turning either capture knob off still strips the arguments entirely.

Enforcement. `SessionStart` fetches the global and `claude-code` flavor MCP policies from `$FLIGHTDECK_SERVER/api` and caches them for the invocation; it also emits one `policy_mcp_warn` / `policy_mcp_block` event per declared server whose decision is not `allow`. `PreToolUse` then gates every `mcp__<server>__<tool>` call through Claude Code's hook decision contract (`hookSpecificOutput.permissionDecision`): a blocked server answers `deny` with the reason `MCP policy blocked tool call to <server> (<scope>, <path>)`, a server unknown to an allowlist-mode policy answers `ask` so Claude Code shows its own permission prompt (an approval is remembered on this machine and answers `allow` next time; a server whose URL cannot be read for certain, such as `https:/host/path` or one with an international host, is asked about at every call, and the prompt says how to write the URL), and allowed or warned servers get no decision so Claude Code's normal flow applies. A policy that cannot be fetched again, at the `SessionStart` after a compaction or a resume, does not switch the gate off: the session keeps the one it fetched before, which may be out of date, until a later `SessionStart` fetches the current one, and the hook logs `cannot fetch the global MCP policy from <server>: <reason>. the one fetched before stays in force.` (or `the flavor MCP policy`). Only a session that has never fetched a policy fails open: its calls proceed, and the same line ends with `no MCP call is checked against it.`

## Enforcement (opt-in)

By default the plugin only observes, apart from the MCP policy gate (see MCP coverage). Run `flightdeck connect claude-code --enforce`, turn on the plugin option **Enforcement** (`/plugin`, flightdeck, Configure options) or set `FLIGHTDECK_ENFORCEMENT=1`, and the session takes directives like a sensor-instrumented agent:

- **Stop.** The dashboard's Stop button (and a fleet-wide stop of the `claude-code` flavor) stops the session: the next tool call is denied and ends the turn, and every later prompt is blocked before it reaches the model. The session closes with `close_reason=directive_shutdown`.
- **Token budgets.** A token policy for the session or its flavor holds it to a budget. At the block threshold the session is stopped as above, with a `policy_block` event. At the warn threshold Claude Code shows you a message. A hook cannot change Claude Code's model, so at the degrade threshold you are told to switch with `/model` rather than switched.

How it works: with enforcement on, a synchronous gate runs before every tool call and every prompt, and the session's `session_start` carries `context.supports_directives=true`. The gate costs one hook process (about 0.2 s) per tool call; with enforcement off its shell check exits in a few milliseconds without starting Node. A stop reaches the session through the response to any of its events or the gate's heartbeat, sent when the session has been quiet for 5 seconds.

Enforcement fails open: if your Flightdeck server is unreachable, tool calls and prompts go through. A stop that already arrived stays in force until the session ends.

## Headless runs, CI and the GitHub Action

The plugin observes `claude -p` the same way it observes an interactive
session; only the way it is loaded and pointed at your stack changes.

**Scripts (`claude -p`).** Load the plugin once per machine, or per run:

```bash
flightdeck connect claude-code   # where the binary is installed; or:
claude plugin marketplace add flightdeckhq/flightdeck
claude plugin install flightdeck@flightdeck-plugins
# or, without installing:
claude -p "..." --plugin-dir /path/to/flightdeck/plugin
```

In a scripted machine setup, the installers connect it without asking when `FLIGHTDECK_CONNECT=claude-code` is set.

Point it at your stack with `FLIGHTDECK_SERVER` and `FLIGHTDECK_TOKEN`
in the environment, or in a settings `env` block, which Claude Code
passes to the plugin's hooks:

```bash
claude -p "..." --settings '{"env": {"FLIGHTDECK_SERVER": "https://flightdeck.example.com", "FLIGHTDECK_TOKEN": "ftd_..."}}'
```

These sessions carry `context.entrypoint=sdk-cli`, and on a CI runner
`context.ci` / `ci_provider`; they keep `flavor=claude-code` and
`agent_type=coding`. A `claude -p` run uses an `ANTHROPIC_API_KEY` in its
environment whenever one is set, so its calls are billed as `metered`.

**`--bare`.** `claude --bare` runs no hooks at all, including those of a
plugin loaded with `--plugin-dir` (checked on Claude Code 2.1.316), so
the plugin reports nothing for a bare run. Leave `--bare` off a run you
want the plugin to report, or report the run through Claude Code's own
OpenTelemetry export, which needs no hooks: see
[Claude Code over OpenTelemetry](../guides/opentelemetry.md#claude-code-over-opentelemetry).
The same export covers CI jobs and cloud sessions that do not install the
plugin.

**GitHub Action.** [`anthropics/claude-code-action`](https://github.com/anthropics/claude-code-action)
installs plugins from a marketplace with its `plugins` and
`plugin_marketplaces` inputs, and takes Claude Code settings in
`settings`:

```yaml
- uses: anthropics/claude-code-action@v1
  with:
    anthropic_api_key: ${{ secrets.ANTHROPIC_API_KEY }}
    plugin_marketplaces: https://github.com/flightdeckhq/flightdeck.git
    plugins: flightdeck@flightdeck-plugins
    settings: |
      {"env": {"FLIGHTDECK_SERVER": "https://flightdeck.example.com",
               "FLIGHTDECK_TOKEN": "${{ secrets.FLIGHTDECK_TOKEN }}"}}
```

The runner must reach the stack, so this needs a Flightdeck deployment
reachable from GitHub's runners (or a self-hosted runner next to it), not
a `flightdeck` on a laptop. A runner torn down right after the run
can lose the session's final flush (see Troubleshooting).

**Python agents on the Claude Agent SDK** are reported by the sensor, not
the plugin: install `flightdeck-sensor[claude-agent-sdk]` and call
`flightdeck_sensor.patch()`. The sensor reports each run as a
`claude_agent_sdk` session, and the plugin sends nothing for a run the
sensor reports, even when the run loads it. See the
[sensor README](../sensor/README.md#framework-support).

## Troubleshooting

### "I don't see my session at all"

When the server does not accept the session's first event, Claude Code shows a warning from the plugin at the start of the session, once:

```
Flightdeck: no answer from http://localhost:4000 (ECONNREFUSED). Start flightdeck, or set FLIGHTDECK_SERVER or the plugin's server option to the address it prints when it starts. Nothing from this session is recorded until the server accepts an event.
```

The same warning names an address that is not a Flightdeck server's (`has no ingestion API at <url> (HTTP 404)`) and a refused token (`refused the access token (HTTP 401)`; the token itself is never printed). The session carries on either way: the plugin fails open.

Quick health check, with the base URL of your server:

```bash
curl -s -o /dev/null -w "%{http_code}\n" "http://localhost:4000/ingest/health"
```

Expected: `200`. If you get `000`, `502`, or `504`, the ingestion endpoint isn't reachable; check the server option or `FLIGHTDECK_SERVER` and that the server is actually running. If you get `401` or `403`, the token is wrong.

### "cannot reach" stderr line on every Claude run

```
[flightdeck] cannot reach http://localhost:4000: ECONNREFUSED. events dropped for this session.
```

The plugin logs one line per failed POST, a few at most per hook invocation: a hook stops sending transcript turns at the first one that fails, so a hook logs one line for the session-start check, one for that turn and one for its own event. A line about an event of a stop or a budget notice ends with `a directive's events are kept for a later hook.` instead. Either the stack is not running, or the server (the `server` option or `FLIGHTDECK_SERVER`) points at the wrong host. Claude Code itself is unaffected: the plugin fails open and exits 0 so hooks remain healthy. The one exception is the `session_end`: its POST is made by the detached SessionEnd worker, whose failed-POST line goes to the worker log instead of the terminal (see below).

### `session_end` never arrives, or the session stays open after exit

The `SessionEnd` hook hands its POSTs to a detached worker process (Claude Code gives SessionEnd hooks 1.5 seconds in total). The worker's stderr is appended to the worker log:

- `~/.claude/plugins/data/<plugin id>/state/session-end-worker.log`, in the plugin's state directory (see *How it works*)
- On a Claude Code that provides no plugin data directory: `$TMPDIR/flightdeck-plugin/session-end-worker.log` (`/tmp/flightdeck-plugin/…` when `TMPDIR` is unset; `%TEMP%\flightdeck-plugin\…` on Windows)

A `cannot reach <server>: <reason>` line there means the final flush or the `session_end` was refused; the session then closes through the server's stale / lost / reaper path. The log also receives the worker's flush-deadline notice, a hook-event parse failure and a `hook failed` line for an unexpected error. The directory is created owner-only (0700; an existing directory is tightened with a best-effort `chmod`), the file owner-only (0600) and opened without following symlinks; the file is truncated once it passes 256 KiB. The worker gives up an unflushed backlog after 20 seconds against a dead server, and a machine torn down right after `claude -p` returns (an ephemeral CI runner) can lose that session's final flush.

### Server was down when Claude Code started; events resume on recovery

Each hook invocation is a fresh Node process with no disk-persisted mute state. When the Flightdeck stack comes back up mid-session, the next hook's POST lands automatically. The server lazy-creates the session row from that first post-recovery event so the session appears in the dashboard with tokens counted from the recovery point onward. No manual cleanup of the state directory is needed.

LLM calls made while the server was unreachable are recovered: each call's `post_call` is read from Claude Code's transcript, a call whose POST failed is released, and the next hook sends it, in order, under the session it ran in (a sub-agent's under its child session, followed by the sub-agent's `session_end` if that failed too). A call still unsent when its session ends is not sent later, by a resumed conversation or otherwise: a call is reported only under the session that was current when it ran. Tool calls are recovered the same way: the hook keeps a small record of a tool event until the server has answered (`tool-calls-<sid>.json`, no content), and when the POST fails a later hook of the session rebuilds the event from that record and the transcript, with the same id. Every other outage-window event (prompts, signals) is lost; the plugin keeps no queue of its own, so it cannot block Claude Code on a stuck one.

A line `N transcript turn(s) older than this session were not sent` means the transcript holds calls from before the current session began that the plugin has no record of sending, typically after its state directory was lost (a reboot in the `$TMPDIR` fallback) or for a conversation copied from another machine. They belong to an earlier session and are not reported under this one.

### `says another program runs this plugin; nothing is recorded`

```
flightdeck: MY_PLUGIN_ROOT says another program runs this plugin; nothing is recorded
```

Every hook writes this line to Claude Code's debug log when a variable the plugin does not know, named `<NAME>_PLUGIN_ROOT`, holds the plugin's own path (see *Under another coding agent*). If you exported it yourself, for example to run `claude --plugin-dir "$MY_PLUGIN_ROOT"`, give it another name or unset it for that run. The names the plugin knows, plain `PLUGIN_ROOT` among them, silence the plugin the same way but write no line.

### Prompts aren't being captured

Check `FLIGHTDECK_CAPTURE_PROMPTS`. If it's `false` or `0` or `off`, prompt content is stripped even though events still ship. The dashboard Prompts tab shows "Prompt capture is not enabled for this deployment" in that case. Set the var to `true` (or unset it) and start a new Claude Code session; old sessions won't retroactively grow content.

### Mid-turn tokens don't update in real time

Token counts surface on `post_call` events. The plugin flushes `post_call` on every `PostToolUse`, so turns that include tool calls surface immediately. Turns with no tool calls (e.g. a plain text response) only produce a `post_call` on `Stop`, which fires after Claude Code finishes responding. This is expected: without a tool use there is no earlier hook to flush on.

### Sessions appear with no LLM calls

Most `post_call` events land via the PostToolUse flush. `Stop` and `SessionEnd` act as backstops for the final turn that had no tool follow-up. If turns are still missing:

- Make sure `SessionEnd` is wired in `plugin/hooks/hooks.json` (the plugin ships with twenty-seven hooks -- `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `Stop`, `StopFailure`, `Interrupt`, `SessionEnd`, `PreCompact`, `PostCompact`, `PostModelSwitch`, `Notification`, `PermissionRequest`, `PermissionDenied`, `UserPromptExpansion`, `PreSkillShellCommand`, `TaskCreated`, `TaskCompleted`, `TeammateIdle`, `CwdChanged`, `DirectoryAdded`, `ConfigChange`, `Elicitation`, `ElicitationResult`, `SubagentStart`, `SubagentStop` -- and a custom `hooks.json` override might have dropped some).
- Check that Claude Code's JSONL transcript is readable at the path the hooks pass in.
- Confirm the session did not exit via `SIGKILL` before the last hook could run.

### Hook reports `/bin/sh: 1: node: not found`

Claude Code invokes hooks through `/bin/sh`, which does not do WSL's automatic `.exe` extension lookup. If your WSL install only has the Windows-side `node.exe` on PATH, the bare `node` invocation in `hooks.json` fails. Install Node.js natively inside WSL:

```bash
# via nvm (preferred, per-user)
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash
nvm install --lts

# or via NodeSource apt (system-wide)
curl -fsSL https://deb.nodesource.com/setup_lts.x | sudo -E bash -
sudo apt install -y nodejs
```

Confirm with `/bin/sh -c 'node --version'`. The plugin requires Node 22 or later (`engines.node` in `package.json`).

## How it works

Fire-and-forget HTTP. Claude Code invokes each hook as a detached child process. The plugin reads the hook event from stdin, resolves session identity (see below), builds an event payload, POSTs it to `$FLIGHTDECK_SERVER/ingest/v1/events`, and exits. On failure the plugin logs one stderr line and exits 0. Claude Code never blocks on the plugin: the hooks that only report run asynchronously, so Claude Code does not wait for them (the MCP policy gate, the MCP approval record, SessionStart and SessionEnd stay synchronous); the rest carry an explicit timeout sized for their normal worst case (10 to 30 seconds instead of Claude Code's default of up to 600), and Claude Code carries on when one runs out; later hooks re-send what it had not sent.

Session identity resolution. Precedence, top wins:

1. `CLAUDE_SESSION_ID` env var.
2. `ANTHROPIC_CLAUDE_SESSION_ID` env var.
3. Marker file cache at `<state directory>/session-<sha256(native session id)[:16]>.txt`, keyed on Claude Code's own per-invocation session id: the `session_id` on every hook event, or `$CLAUDE_CODE_SESSION_ID` from the hook environment when the payload has none. The first hook of an invocation writes it; every later hook in the same run reads it verbatim.
4. A fresh random UUID (RFC 4122 v4), written to that marker file. Each Claude Code invocation is therefore one session row; continuity across invocations lives in `agent_id`, a stable UUID derived from agent type, `user@hostname`, client type and agent name. The native Claude Code session id travels alongside as `context.claude_code_session_id`, so a dashboard session maps back to its transcript.
5. When neither the hook event nor the environment names a session (a caller other than Claude Code), the marker is keyed on `sha256(cwd)[:16]` and the plugin prints one stderr warning.
6. An ephemeral `sha256(time, pid, cwd)[:32]` when the state directory itself is unusable.

`SessionEnd` deletes the marker, so `/clear`, a `--resume` or a new `claude` run mints a fresh session id (delete the state directory by hand to force one earlier). A run that ends without `SessionEnd` (a crash or a reboot) leaves the marker in place, so resuming that conversation with `--resume` within seven days continues the same Flightdeck session (a fork, or a reboot in the `$TMPDIR` fallback, starts a new one). A session `SessionStart` mints records how much of the conversation was on disk, and sends only the transcript turns written after that, so a resumed conversation's history stays with the sessions it ran in.

SessionEnd and the 1.5 s budget. Claude Code gives SessionEnd hooks 1.5 seconds in total before it exits, and a plugin cannot raise that. The SessionEnd hook therefore does no network work itself: it resolves the session id, deletes the markers above, and re-launches this same script as a detached worker (`observe_cli.mjs --session-end-worker`, hook event on stdin, session id in `CLAUDE_SESSION_ID`) which flushes any remaining transcript turns and POSTs the `session_end`; the worker never touches the session markers and stops an unflushed backlog after 20 seconds. The hook waits up to 0.8 s for the worker, so a local or fast server receives the events before Claude Code exits; past that the worker keeps running on its own. Its stderr goes to the worker log described under *Troubleshooting*.

No background threads inside a hook. No polling. The plugin persists two things across hook invocations: the approvals you gave for MCP servers, in `~/.claude/flightdeck/remembered_mcp_decisions-<hash of the token>.json`, and a small set of markers in its state directory. That is `$CLAUDE_PLUGIN_DATA/state`, the persistent data directory Claude Code gives each plugin (`~/.claude/plugins/data/<plugin id>/`), which survives reboots and plugin updates; on a Claude Code that does not set `CLAUDE_PLUGIN_DATA` it is `$TMPDIR/flightdeck-plugin/`. It holds:

- `session-<hash>.txt`: the session id for the current Claude Code invocation (a random UUID), keyed on the native Claude Code session id.
- `minted-<sid>.txt`: when `SessionStart` minted the session, and for each of the conversation's transcripts how many bytes it held then, with a digest of the last ones (no text); the session sends only the transcript turns after those. Kept past `SessionEnd`, for the SessionEnd worker and late hooks.
- `mcp-policy-<sid>.json`: the MCP policy fetched at `SessionStart` and read by every `PreToolUse`, kept as it is when a later `SessionStart` cannot fetch it; deleted at `SessionEnd`.
- `started-<sid>.txt`: marks that the server accepted the session's `session_start`, so later hooks do not send another.
- `starting-<sid>.txt`: held by the one hook sending a session's `session_start` while concurrent hooks (parallel tool calls, a sub-agent's first hooks) skip it.
- `start-pending-<sid>.json`: the `id`, time and prompt id of a `session_start` sent and not yet acknowledged; every later send of it (`SessionStart`'s second attempt, a later hook's, and for a sub-agent's child session `SubagentStart`'s and a hook's inside the sub-agent) is the same event, so a server that stored one and answered late keeps one. Removed once one is acknowledged, and at `SessionEnd`.
- `start-notice-<sid>.txt`: marks that the session's "not recorded" warning was shown, so a `SessionStart` after a compaction does not repeat it; removed at `SessionEnd`.
- `model-<sid>.txt`: caches the model name so `pre_call` events on older Claude Code versions can carry a non-null model.
- `endpoint-<sid>.json`: the session's billing mode and platform, decided at `SessionStart`.
- `model-switch-<sid>.json`: the model the session last switched to and when, so the next `pre_call` is labelled with it.
- `cwd-<sid>.txt`: the directory the session's hooks last ran in, so a hook in a different one reports `cwd_changed`.
- `control-<sid>.json`: with enforcement on, a stop or budget notice a directive set and the events it still owes, each directive with the prompt id it arrived in and the process sending its events; a later hook sends the ones whose POST failed or whose process died, and the `SessionEnd` worker deletes the file once nothing is owed.
- `directives-<sid>.jsonl`: with enforcement on, each directive the server sent the session, written the moment it arrives; `control-<sid>.json` takes them in from here, and the two are deleted together.
- `git-<hash>.json`: the git commit, branch and repo name, probed once per session and working directory instead of on every hook.
- `emitted-<messageId>.txt`: per-message dedup so Stop / SessionEnd and a resumed conversation don't re-emit turns that were already sent. It names the hook process that claimed the turn until the server accepts it, then is empty; a failed POST removes it so the next hook sends the turn again, a turn the server refused as invalid is marked `refused`, and `SubagentStop` or the SessionEnd worker sends a turn whose claimant died before any of that.
- `ended-<hash>.txt`: the id of the session that just ended, so a hook still running after `SessionEnd` reports under it instead of starting a new session; the next `SessionStart` removes it.
- `subagent-ended-<child sid>.txt`: a sub-agent's child session that `SubagentStop` closed, or that was ended because the sub-agent was interrupted, with the time of that end, so a hook still running after it does not re-open it; the sub-agent's next `SubagentStart` (a resume) removes it.
- `subagent-ends-<sid>.json`: the sub-agent `session_end`s of a session that are not accepted yet, each with the process sending it; a later hook sends one whose POST failed or whose process died.
- `tool-calls-<sid>.json`: the tool events of a session the server has not answered yet, keyed by `tool_use_id`, each with what only the hook knows (tool name, failure, duration, MCP server, time, prompt id) and no content; a later hook rebuilds one whose POST failed from it and the transcript.
- `session-end-worker.log`: stderr of the detached SessionEnd workers (failed POSTs, the flush-deadline notice, parse failures, `hook failed` lines); owner-only, opened without following symlinks, truncated once it passes 256 KiB.

The directory is created owner-only (0700; an existing one is tightened with a best-effort `chmod`). Values copied from the hook payload and the environment are bounded before they leave the machine, in UTF-8 bytes as ingestion counts them: the run-mode signals and `end_reason` at 64 bytes, `server_name`, `tool_name`, `tool_use_id` and the `mcp_server` fields at 256, the error message at 1000 characters; anything longer, or containing control characters, is dropped or cut rather than sent.

All of these are safe to delete; the plugin recreates what it needs on the next hook. Once a day the first `SessionStart` deletes every file no hook has used for seven days, so the directory stays bounded. Every hook refreshes its own session's files, so only a session that has run no hook for a week loses them; resuming it starts a new Flightdeck session.

Windows. The script's entry check resolves both its own path and the invoked one (realpath, case-insensitive on Windows), so a forward-slash or differently cased `${CLAUDE_PLUGIN_ROOT}` expansion or a symlinked plugin directory still runs the hook.

For the deeper architecture (ingestion pipeline, session state machine, NOTIFY/WebSocket push, revive/create semantics), see ARCHITECTURE.md.

## Testing

The plugin has a Node-only unit suite using the built-in test runner (no npm dependencies, matching the plugin's zero-dep constraint):

```bash
cd plugin
node --test tests/*.test.mjs
```

Or via the top-level Makefile: `make test-plugin`. The suite covers the uuid5 helper (Python-canonical vectors), the session-identity resolution chain, the end-to-end hook flow against an in-process capture server, and replays of hook payloads recorded from real Claude Code sessions in which every emitted event is checked against the ingestion validator's rules -- a stub server accepts anything, so without that check a payload the real API rejects with 400 would pass the suite while the plugin fails open and drops it. The recordings of 2.1.316 and 2.1.358 (`tests/fixtures/claude-code-<version>/`) also carry the sessions' transcripts, so the replay checks each model call's tokens against the transcript: a Bash call that needs permission, an MCP tool call, a sub-agent and a slash command, and on 2.1.358 also interrupts, a command moved to the background, an added directory, an attached image, a model id with a context-window tag, a sub-agent's hand-back and a compaction.

**A new Claude Code version.** [`tests/tools/README.md`](tests/tools/README.md) has the steps: compare the hook types, record the fixtures, and run the live suite (`tests/live_claude.test.mjs`), which loads the plugin into real `claude -p` runs against a capture server that applies the ingestion validator's rules. The last two make real model calls, and run on a copy of Claude Code that cannot reach your own setup. The live suite is skipped unless asked for.

## Updating

A marketplace install stays on the version it was installed at. Claude Code auto-updates plugins only from a marketplace whose auto-update you turned on (**Marketplaces** in `/plugin`, select `flightdeck-plugins`, **Enable auto-update**); otherwise run:

```bash
claude plugin update flightdeck@flightdeck-plugins
```

or `/plugin marketplace update flightdeck-plugins` inside a session. A new copy is fetched only when the plugin version changes, which every Flightdeck release does. `claude --plugin-dir` loads the checkout directly, so there a `git pull` is the update.

## Uninstall

```bash
flightdeck connect claude-code --remove
```

That uninstalls the plugin with its saved options (the server, the token and enforcement), and Claude Code deletes the plugin's data directory with it; on a terminal it asks first, and a script adds `--yes`. The `flightdeck-plugins` marketplace stays: `claude plugin marketplace remove flightdeck-plugins` removes it too. Without the `flightdeck` binary, `claude plugin uninstall flightdeck@flightdeck-plugins` removes the plugin; `claude --plugin-dir` loads it for one session only and leaves nothing to remove. Remove the plugin before you uninstall Flightdeck itself: a plugin left installed warns at the start of every Claude Code session that it cannot reach the server.

The approvals you gave for MCP servers stay in `~/.claude/flightdeck` and count again when the plugin is installed with the same token: delete that folder to forget them.

Removing the plugin deletes nothing on the server. The sessions and events it reported stay in Flightdeck's database until you delete that database: the data dir, or the Postgres database.
