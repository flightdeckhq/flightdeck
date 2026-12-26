# Payloads of coding agents that do not export OpenTelemetry

One directory per agent, version and scenario:
`<agent>-<version>/<scenario>/`, where `<agent>` is the name
`flightdeck connect` uses. An agent whose own OpenTelemetry export is
mapped is in `tests/fixtures/otlp/` instead, with its hooks' payloads
beside the requests of the same run. GitHub Copilot is in both: here the
log it writes, there its export.

## The manifest

Every scenario of a coding agent, in either tree, has a `manifest.json`:

| Key | Meaning |
|---|---|
| `scenario`, `about` | the directory's name, and what it shows |
| `agent`, `version` | together the parent directory's name |
| `system` | where it ran, for example `Linux x86_64`. Not in one that is `written from source` |
| `commands` | the commands, each a list of words. Not in one that is `written from source` |
| `content` | whether prompts and answers were sent: `true` or `false` |
| `source` | where the payloads come from, below |
| `requests`, `hooks`, `files` | lists of `{"file": ...}`: OTLP requests, what the agent's hooks read, anything else. Together they name every file of the scenario |

| `source` | Meaning | Also needs |
|---|---|---|
| `recorded` | this repository's recorder ran the real program | |
| `edited recording` | recorded requests changed by hand, for what no recording shows | `edited_from` (the scenarios), `edits` |
| `third-party capture` | somebody else recorded it | `project`, `licence` |
| `written from source` | nobody recorded it and nothing ran; it was written from the agent's code or documentation | `written_from` |

**Only a `recorded` scenario lets a guide or the changelog call a
behaviour supported.**

Only Cursor's scenarios can be `written from source`, and only under
`cursor-docs-<date>/` (`HAND_WRITTEN` in `tests/otlp/fixture_checks.py`). The rule
below asks nothing of such a scenario, so a recording of another agent must not
pass as one.

`tests/otlp/fixture_checks.py` checks every file and manifest of both
trees. `tests/integration/test_otlp_fixtures.py` runs it.

## What the texts may say

One rule for every coding agent, here, in `tests/fixtures/otlp/` and in
`plugin/tests/fixtures/`. `tests/otlp/content_rule.py` is the rule in code.

| Stays | |
|---|---|
| Structure | names, ids, times, paths, numbers, flags. One word counts as a name, except where a real model speaks |
| Ours | what a scenario types (its manifest's `commands` say it), what our files, tools and hooks answer, what the stub model says |
| Asked for | of a real model, what the prompt asks for word for word: `bravo line`, `cat three.txt`. In the arguments of its tools one word stays too |
| Fixed words of the agent | the few that a mapping, a plugin or a test tells something by |

Never in a recording: the agent's own system prompt, what its tools and their
parameters are for, a real model's prose, and any other text nobody listed. A
placeholder says what was there and its length in characters, without the white
space around it: `[system prompt: 1806 characters]`. The kinds are `system
prompt`, `tool description`, `prompt`, `model text`, `tool output`, `error`,
`image data` and the agent's name with `text` (`[OpenCode text: 13
characters]`). Cursor's list has others, below.

`tests/otlp/recorded_words.py` has the lists of Claude Code's telemetry, Codex,
Gemini CLI and OpenCode, with the reason for each fixed word. The others are
elsewhere:

| Of | List |
|---|---|
| Copilot | `tests/agents/copilot_contract.py` |
| The Claude Code transcripts | `plugin/tests/tools/hook-recorder/contract.mjs` |
| Cursor | the Go package `internal/connect/cursorpayload` |

When a test needs another text, add it there and record the scenario again: a
text that was left out does not come back.

**A recording of Cursor cannot be committed yet.** Its scenarios are written by
hand, so the rule asks nothing of them, and the Go package's own test holds them
to [Cursor's list](#what-a-committed-cursor-payload-holds). One that is
`recorded` is refused by `tests/integration/test_recorded_content.py`, because
`recorded_words.py` has no entry for Cursor. The first recording needs one, and
the entry has to make the rule know five kinds of placeholder that Cursor's
recorder writes and `content_rule.py` does not know: `path`, `id`, `name`,
`server address` and `not listed`. That comes before the recording is committed.

The recorders reduce before they write. **A recording made with an older
recorder is reduced by**

```
python tests/otlp/reduce_recording.py <folder>
```

which takes a scenario or a whole version of Claude Code's telemetry, Codex,
Gemini CLI or OpenCode, and changes nothing the second time. Run it on a copy
outside the repository and commit the result only: a commit stays in the
history. `tests/integration/test_recorded_content.py` fails on a committed
recording that holds more. It names the file and the field, never the text.
A scenario that is `written from source` is its author's own words, and the rule
asks nothing of it. That holds under `cursor-docs-<date>/` only: anywhere else
the manifest is refused and the texts are held to the rule all the same.

## OpenCode

`opencode-<version>/` is recorded by `tests/agents/record_opencode.py`: the
real program in the agent sandbox (`tests/agents/README.md`), with the
recorder plugin of `plugin/tests/tools/opencode-recorder/` in its plugin
folder. `plugin/tests/opencode_replay.mjs` plays a recording to a plugin,
and `plugin/tests/opencode_fixtures.test.mjs` tests both.

```
npm install --prefix ~/.cache/fd-opencode --ignore-scripts @opencode/cli-linux-x64@<version>
python tests/agents/record_opencode.py --opencode ~/.cache/fd-opencode/node_modules/@opencode/cli-linux-x64/bin/opencode
```

OpenCode 1 is the package `opencode-linux-x64`, its program in `bin/` too.
The scenarios marked P make a few short calls to a provider
(`claude-haiku-4-5` with `ANTHROPIC_API_KEY`, `gpt-5.4-mini` with
`OPENAI_API_KEY`). The others run against `tests/agents/stub_model.py`, and
`--stub-only` records just those. OpenCode 1 takes minutes for each: with a
plugin, its first start in a new home installs an npm package.

| Scenario | Versions | What it exercises |
|---|---|---|
| `prompt` | 2.6.7 | one model call, and the one for the title |
| `read-file` | 1.19.6 P, 2.0.32, 2.6.7 P | two model calls with a built-in tool between them; 2.0.32 reports no first token |
| `reasoning` | 1.19.6 P, 2.6.7 P | reasoning tokens apart from the output, at the variant `high` |
| `subagent` | 1.19.6, 2.0.32, 2.6.7 P | a sub-agent: its session, its prompt and its answer. In 2.6.7 it works in the background and its result is a new message; in 2.0.32 the parent waits for it |
| `subagent-nested` | 2.6.7 | a sub-agent that starts one of its own. The outer one ends its run while the inner one works, and is woken by its result |
| `subagent-twice` | 2.6.7 | a sub-agent called again after it answered: one session, two runs |
| `subagent-stopped` | 2.6.7 | a sub-agent interrupted in its answer; the parent is told that it was cancelled |
| `retry` | 2.6.7 | HTTP 500 once, then an answer |
| `auth-error` | 1.19.6, 2.6.7 | HTTP 401. OpenCode 1 says it in `session.error` and in the message, and sends `session.idle` twice |
| `no-route` | 2.6.7 | a model that does not exist: `session.execution.failed` and no step |
| `mcp-code-mode` | 2.0.32, 2.3.2, 2.6.7 | two calls of an MCP tool inside one `execute`, beside a built-in tool. The server is configured as `demo.srv`, its tool is `demo_srv_echo`. In 2.0.32 both calls have the id of the `execute`; only 2.6.7 has `info` and `codemode` |
| `mcp-direct` | 1.19.6, 2.6.7 | the same tool called directly |
| `mcp-one-namespace` | 2.6.7 | `demo.srv` and `demo_srv`: one tool name, and nothing says which server ran |
| `mcp-asked`, `mcp-asked-rejected` | 2.6.7 | two calls inside one `execute` whose permission is a question, answered `once` by `--auto` and `reject` without it. The question names the `execute` and the call's tool and input. Rejected, both calls end before the events with the answers |
| `mcp-cut-short` | 2.6.7 | the first of two calls inside one `execute` is refused by a throw, which ends the script and cuts the second one short: neither has a `tool.execute.after` |
| `mcp-refused` | 1.19.6, 2.6.7 | a throw in `tool.execute.before`: the tool does not run and the model gets the message |
| `permission-asked-auto`, `permission-asked-rejected` | 2.6.7 | `permission.evaluate` set to `ask`: `--auto` answers `once`, `opencode run` without it `reject` |
| `stop-in-answer`, `stop-in-tool` | 2.6.7 | `session.interrupt`. In an answer the failed step has no tokens; in a tool it has them, and they come after the interrupt |
| `stop-in-context`, `stop-in-compaction` | 2.6.7 | a throw in those hooks: the run ends with our message and the totals do not move |
| `stop-in-params` | 1.19.6 | the same for a throw in `chat.params` |
| `compaction-and-delete` | 2.6.7 | a compaction by hand, whose tokens reach the totals before `session.compaction.ended`; then `session.deleted` |
| `background-compaction` | 2.6.7 | a context that is nearly full after the first prompt: the summary is made at once, and its tokens reach the total then. `session.compaction.ended` names them again at the second prompt |
| `archived` | 2.6.7 | a session archived after its first prompt, then resumed with a second: `session.archived`, and nothing says that it goes on |
| `moved` | 2.6.7 | a session moved to another folder, then resumed there: `session.moved` on the first instance, the next hooks on the second |
| `switch-model` | 2.6.7 | `session.switchModel` during a run: the next step uses the new model |
| `two-folders` | 2.6.7 | one server, a session in each of two folders: an instance per folder, hooks only on its own, events on both |
| `reload-in-answer` | 2.6.7 | the plugin's file replaced during an answer: the old instance closes, then the new one gets the rest |

A manifest has beside the keys above `provider`, `config` (OpenCode's
settings), `acts` (what the recorder plugin did to the run) and `runs`: the
folder, the exit status and the errors `opencode run` printed. The MCP
servers' settings hold values that start with `planted-`, for a test that no
event repeats them.

`records.jsonl` has one line per record, in the order it was written:

| Key | Meaning |
|---|---|
| `n`, `t` | its number from 0, and the time in unix milliseconds |
| `inst` | which instance of the plugin, from 0 |
| `kind`, `name` | `setup`; `event` with the event's type; `hook` with the hook's name; `answer` with the call it answers; `act` with what the recorder did; `cleanup`, `start` and `end` |
| `data` | an event as published; a hook's arguments before anything changed them (`event` in OpenCode 2, `input` and `output` in OpenCode 1); a call's `input` with its `result` or `error` |

OpenCode 1 loads the plugin twice: `server()`, and `setup()` with a context
that has no events and no sessions.

`[opaque]` stands for a provider's own blob, such as encrypted reasoning.
The texts follow the [rule](#what-the-texts-may-say). In the hook of a model
call each system prompt has its length, `[dropped by the recorder]` stands for
the history, and of the tools only the names are kept. The recordings
`mcp-asked`, `mcp-asked-rejected`, `mcp-cut-short`, `subagent` of 2.0.32,
`subagent-nested`, `subagent-twice` and `subagent-stopped` have
`[dropped by the recorder]` for the system prompts too: they were made before
a placeholder said the length.

Not recorded: a login with a plan, OpenCode Desktop, `session.generate`, a
session that is forked.

## GitHub Copilot CLI

`copilot-<version>/` is recorded by `tests/agents/record_copilot.py`; the
command is in `tests/fixtures/otlp/README.md`. A scenario holds

- `session-state/<session>/events.jsonl`, Copilot's log of the session, and
  the archives it was rotated into (`events.1.jsonl`, `events.2.jsonl`), one
  JSON record on a line;
- `hooks/`, what each hook read. The payload does not name its event; the
  file and the manifest do.

Both are [reduced](#what-a-committed-copilot-log-holds). Beside the usual
keys a manifest has `provider`, `offline`, `config` (the hook file), `runs`,
`tokens` (per session, the sum of the usage records and what Copilot's last
`session.shutdown` says), `detached` (what the probe hook found) and, per
hook, `watched`: how many records each log had on the disk when the hook
started.

The scenarios marked P run against a provider (`gpt-5.4-mini`,
`claude-haiku-4-5`), the others against `tests/agents/stub_model.py`. Those
marked with 116 are recorded with 1.0.116 too, the oldest version with the
hooks and the usage records.

| Scenario | | What it exercises |
|---|---|---|
| `shell-tool` | 116 | two model calls with a shell command between them |
| `shell-tool-openai`, `shell-tool-anthropic` | P | the same with a provider; the second call reads the cache |
| `log-late` | 116 | the connector's five hooks only, and how much of the log is there at each |
| `saved-provider` | | the model from `providers.json` |
| `file-tools`, `apply-patch` | | the arguments of `create`, `edit`, `view`, `grep`, `glob` and of the patch tool, with `planted-file-body` in them |
| `subagents-nested` | 116 | a sub-agent that starts another |
| `subagent-in-background` | | a sub-agent that works on after the answer |
| `mcp-sources` | 116 | servers of the user, the workspace, a plugin and the command line, two names in two places |
| `mcp-refused`, `mcp-asked` | 116 the first | a `preToolUse` hook that denies, and one that asks where nobody can answer |
| `terminal-mcp-asked` | | the question on the screen (`runs.question`), answered with yes and with Escape |
| `mcp-hook-fails` | | a `preMcpToolCall` hook that exits 3 |
| `prompt-blocked` | 116 | a `userPromptSubmitted` hook that answers `block` |
| `every-tool-refused` | P | what a model does when its tools are refused with the words of a stop |
| `stop-at-permission`, `stop-in-subagent` | 116 the first | a `permissionRequest` hook that answers `interrupt` |
| `hook-missing-binary` | 116 | a hook whose program is gone, with `\|\| exit 0` and without |
| `hook-detached`, `hook-detached-sandboxed` | 116 | what a hook reaches and whether its process lives on, without and with Copilot's command sandbox |
| `resume`, `terminal-clear`, `terminal-fork`, `terminal-rewind`, `terminal-compact` | 116 the first | the commands that change a session |
| `terminal-interrupted` | | Escape in the middle of an answer |
| `auth-error`, `unknown-model`, `retry` | 116 the first | HTTP 401, 404, and 500 once |
| `terminal-rotation` | | a log rotated twice |

What a reader of the log has to know, each shown by the scenario named:

- **The log is late.** Copilot writes about 0.1 s after the last record, so
  a run without pauses reaches the disk in one piece at its end. At
  `sessionStart`, `userPromptSubmitted` and the first `preToolUse` there is
  no file (`log-late`). A `preToolUse` hook that waits finds its call, with
  the server's name, after less than 0.1 s (`mcp-sources`, `waited_secs`).
- **A usage record's identity** is `usage.accounting` (`sourceSessionId`,
  `sequence`). A fork copies the records with it; a sub-agent counts under
  an id of its own that is neither the log's session nor its `agentId`.
- **A compaction's call has no usage record**, and `session.shutdown` leaves
  it out too. Its tokens are in `session.compaction_complete`, for one or
  more requests together and without reasoning tokens (`terminal-compact`).
- **A rewind takes records out**, usage included; `session.shutdown` still
  counts them (`terminal-rewind`). Everywhere else the usage records of a
  log add up to its `session.shutdown`.
- **A rotated log begins with copies** marked `checkpoint`. They hold no
  usage record. Some have an id of their own and less in them than the
  original, and one is a `session.shutdown` in the middle of a session
  (`terminal-rotation`).
- **`sessionEnd` can run before the work is over** and then once more:
  `copilot -p` runs it after the answer and again when its sub-agents are
  done (`subagent-in-background`).
- **`hook.start` records repeat** the prompt and the arguments of every tool.
- On a provider of one's own no usage record says so: there is no `isByok`
  and no `providerType`, only `apiEndpoint`.
- A server given with `--additional-mcp-config` has `mcpConfigSource: user`,
  as one of the user's file has (`mcp-sources`).

### What a committed Copilot log holds

The rule above, and of the fields only those a reader takes: structure and
usage, not the text of a session. `tests/agents/copilot_contract.py`
is the list, and the recorder writes nothing else.
`tests/integration/test_copilot_recordings.py` fails when a committed log or
hook payload holds a record type or a field that is not on it, or a text that
is neither a placeholder nor listed; the message names the file, the line and
the field, never the text. In a field for an id, a name, a time or a path, one
word of up to 119 characters without a space counts as such a value and is
accepted as it is, so read those fields yourself before you commit a new
recording.

| Record | Fields of `data` |
|---|---|
| Every record, outside `data` | `id`, `timestamp`, `parentId`, `type`, `agentId`, `occurredAt`, `checkpoint` |
| `session.start`, `session.resume` | `sessionId`, `version`, `copilotVersion`, `startTime`, `resumeTime`, `eventCount`, `selectedModel`, `reasoningEffort`, `context` (`cwd`, `gitRoot`, `branch`) |
| `session.model_change` | `previousModel`, `newModel`, `reasoningEffort`, `source` |
| `user.message` | `content`, `messageId`, `interactionId`, `turnId`, `source`, `agentAuthored` |
| `assistant.message` | `messageId`, `interactionId`, `turnId`, `model`, `apiCallId`, `requestId`, `phase`, `chunkIndex`, `chunkCount`, `outputTokens`, `content`, `reasoningText`, `reasoningBlocks` (`provider`, `blocks`), `toolRequests` (`toolCallId`, `name`, `type`, `arguments`, `mcpServerName`, `mcpToolName`); `reasoningOpaque`, `encryptedContent` and a block's `signature` and `encrypted_content` are emptied: they can hold an account's id |
| `session.usage_record` | `apiCallIdFromUsageId`, `usage`: `accounting`, `apiCallId`, `providerCallId`, `model`, `responseModel`, the five token counts, `duration`, `timeToFirstTokenMs`, `reasoningEffort`, `finishReason`, `initiator`, `apiEndpoint`, `isByok`, `byokKind`, `modelProvider`, `providerType`, `aiCreditsStatus`, `copilotUsage` (`totalNanoAiu`) |
| `tool.execution_start` | `toolCallId`, `toolName`, `arguments`, `mcpServerName`, `mcpToolName`, `mcpConfigServerName`, `mcpConfigSource`, `mcpTransport`, `model`, `turnId` |
| `tool.execution_complete` | `toolCallId`, `success`, `result` (`content`, `detailedContent`), `error` (`code`, `message`), `shellExecution` (`exitCode`), `interactionId`, `model`, `turnId` |
| `subagent.started`, `.completed`, `.failed` | `toolCallId`, `agentName`, `agentDisplayName`, `interactionId`, `model`; at the start `parentId`, `agentType`, `agentDescription`, `executionMode`; at the end `durationMs`, `totalTokens`, `totalToolCalls`, `cancelled`, `error` |
| `session.compaction_start`, `_complete` | `compactionAttemptId`, `trigger`, `model`, `currentTokens`, `success`, `outcome`, `failureReason`, `error`, `customInstructions`, `summaryContent`, `preCompactionTokens`, `postCompactionTokens`, `compactionTokensUsed` (`model`, `requestCount`, `duration`, the token counts, the credits) |
| `session.error` | `errorType`, `errorCode`, `providerErrorType`, `providerErrorCode`, `statusCode`, `message`, `turnId` |
| `session.shutdown` | `shutdownType`, `errorReason`, `modelMetrics` (per model `requests.count`, the token counts, `totalNanoAiu`), `totalNanoAiu` |
| `session.journal_link` | `previousFile`, `sessionId`, `version` |
| `session.info`, `abort` | `infoType`; `reason` |
| `permission.completed` | `requestId`, `toolCallId`, `result` (`kind`, `interrupt`) |
| `hook.start`, `hook.end` | `hookInvocationId`, `hookType`; `input`, by the list for a hook's payload; `success` |
| `assistant.turn_start`, `assistant.turn_end`, `instruction.update`, `permission.requested`, `session.context_changed`, `session.fusion_change_checkpoint`, `session.tool_baseline`, `session.usage_checkpoint`, `subagent.configured`, `subagent.selected`, `system.message`, `system.notification` | nothing: the record is there with its place in the log and says `omitted` |

A field on the list need not be in a recording: a plan's credits, for one, are
in none. The recorder refuses a log with a record type that is in no row.

Of a hook's payload:

- which event, session, sub-agent and call: `hook_event_name`, `hookName`,
  `sessionId`, `timestamp`, `cwd`, `transcriptPath`, `agentId`, `agentName`,
  `agentType`, `parentAgentId`, `toolCallId`;
- a session and a turn: `source`, `reason`, `stopReason`,
  `stop_hook_active`, `initialPrompt`, `prompt`, `response`;
- tools: `toolName`, `serverName`, `toolArgs`, `toolInput`, `arguments`,
  `toolCalls` (`id`, `name`, `args`), `toolResult` (`resultType`,
  `textResultForLlm`);
- the rest: `error` (a text, or `name` and `message`), `errorContext`,
  `recoverable`, `trigger`, `customInstructions`, `notificationType`,
  `notification_type`, `title`, `message`.

The payloads beside an OpenTelemetry export follow the rule of that tree
(`tests/fixtures/otlp/README.md`).

A text that is not listed is a placeholder with what was there and its
length in characters, without the white space around it:
`[tool output: 61 characters]`. The kinds are `prompt`, `model text`,
`tool output`, `Copilot text` and `error`. Of a tool's arguments the names,
numbers and flags stay. The texts that stay:

| Text | Why |
|---|---|
| The prompts of the scenarios (`PROMPTS`) | the first thing a reader reports, and what tells the runs of a session apart |
| The stub model's answers and tool arguments (`SCRIPTED`) | the mapping of a reply and the cutting of each tool's arguments are tested with them |
| `planted-file-body`, `planted-file-body-2` and the lines of `note.txt` | a test searches for them in what a reader sends. They stay in the middle of a text too, such as a diff |
| `Flightdeck: refused for the recording` and `Flightdeck: this session was stopped. ...` | a reader has to know its own refusal when it comes back |
| Three beginnings of Copilot's in front of them (`WRAPPERS`) | it can know it only by the whole beginning |

Of a real model's words only `bravo line` stays, the answer its prompt asks
for, also when it calls a tool with the stub's words. In a manifest,
`runs.question`, which Copilot drew on the screen, follows the same rule.

When a reader starts to take another field, or a test needs another text, add
it to `copilot_contract.py` with its reason and to this section, and record
the scenarios that show it again: a field that was left out does not come back.

Not recorded: a signed-in Copilot (AI credits, `initiator` and model names
of GitHub's own models, the built-in GitHub MCP server), VS Code and the
Copilot app, macOS and Windows.

## Cursor

**Nothing here is a recording.** Cursor needs an account, so no script and no
test runs it. `cursor-docs-<date>/` is written by hand from public pages as
they read on that date, and every manifest says so: `source` is `written from
source`, `origin` that no Cursor ran, `written_from` the pages with the date
each was read, and `assumed` what the pages leave open and how the scenario
fills it. The ids, versions, counts and texts are made up.

Most of a payload is on the documentation page. These things are not, and a
scenario that has one names the page it is from:

| What | Where it is said |
|---|---|
| The four token counts of `stop` and `afterAgentResponse`, `subagent_id` in `subagentStop` | the vendor's staff, forum.cursor.com/t/168317 |
| `session_id` on every hook | a user's list, confirmed by staff, forum.cursor.com/t/165492 |
| No prompt, answer or `stop` hook under `cursor-agent -p` | staff, forum.cursor.com/t/169059 |
| `/c:/` before a Windows folder | a user, forum.cursor.com/t/154608 |
| What `cursor-agent` does at an interrupt, with a sub-agent, at an edit and on Auto | another project's published notes, github.com/judell/bram |
| `tool_use_id` in `beforeMCPExecution` | another project's published payloads, github.com/rxm7706/local-recipes |

From the last two only field names and the order of the hooks are taken, no
payload.

Beside its manifest a scenario has one file, `hooks.jsonl`, with a line for
each hook: `t`, when it started in milliseconds, and `payload`, what Cursor
hands to it. The recorder adds two members where they apply:
`byte_order_mark`, `true` when one or more stood before the payload, and
`problem`, in place of a payload the recorder could not take, with a sentence
of its own about why (no input, too large, or no JSON object and its number of
bytes). Hooks that start within 20 ms of each other run at the same time.

| Scenario | Program | What it exercises |
|---|---|---|
| `turns` | desktop | two turns of one chat, the first with two tools; a prompt outside ASCII; no end |
| `tool-failures` | desktop | a tool that fails, one that takes too long, one that a hook refused |
| `subagent` | desktop | `subagentStart` and `subagentStop` around a sub-agent with a tool of its own |
| `compactions` | desktop | two compactions in one turn |
| `windows-paths` | desktop | a workspace on a Windows drive |
| `mcp` | `cursor-agent` | one tool name at two MCP servers, by address and by command |
| `edit` | `cursor-agent` | one change of a file: a `Read` and a `Write` under one `tool_use_id` |
| `auto-model` | `cursor-agent` | `default` as the model, and the thought that names the real one; a tool call's id with a line break |
| `interrupted-answer`, `interrupted-tool` | `cursor-agent` | the two `stop` hooks of an interrupt, in both orders; a tool's failure after them |
| `cli-subagent`, `cli-background-subagent` | `cursor-agent` | a sub-agent that no hook ties to its parent before `Task` answers, and one that outlives the turn |
| `headless` | `cursor-agent -p` | tools only |

`internal/connect/hookplayer` plays a scenario to the hooks a connector
installed (`go run ./internal/connect/hookplayer/play`). A person who has
Cursor can record what it really sends: `tests/agents/README.md` has the
steps.

### What a committed Cursor payload holds

Structure and usage, not the text of a chat, as for Copilot.
`internal/connect/cursorpayload` is the list, the recorder writes nothing
else, and `go test ./internal/connect/cursorpayload` fails when a committed
scenario has another file, a line another member or a payload more than is
listed, when a payload written by hand has a field that no page of its
manifest has, and when this section misses something of the list. Its messages
name the file, the line and the field, never the text.

| Hook | Fields |
|---|---|
| Every hook | `conversation_id`, `generation_id`, `session_id`, `hook_event_name`, `cursor_version`, `model`, `model_id`, `model_params` (`id`, `value`), `workspace_roots`, `transcript_path`, `user_email`, `composer_mode` |
| `sessionStart`, `sessionEnd` | `is_background_agent`; `reason`, `final_status`, `duration_ms`, `error_message` |
| `beforeSubmitPrompt` | `prompt`, `attachments` (`type`, `file_path`), and the four token counts, which were seen to repeat the last turn's |
| `preToolUse` | `tool_name`, `tool_input`, `tool_use_id`, `cwd`, `agent_message` |
| `postToolUse`, `postToolUseFailure` | the same without `agent_message`, and `duration`; `tool_output`; `error_message`, `failure_type`, `is_interrupt` |
| `beforeMCPExecution`, `afterMCPExecution` | `tool_name`, `tool_input`, `tool_use_id`, `mcp_server_name`, `mcp_server_url`, `url`, `command`; `result_json`, `duration` |
| `subagentStart` | `subagent_id`, `subagent_type`, `subagent_model`, `task`, `parent_conversation_id`, `tool_call_id`, `is_parallel_worker`, `git_branch` |
| `subagentStop` | `subagent_id`, `subagent_type`, `status`, `task`, `description`, `summary`, `duration_ms`, `message_count`, `tool_call_count`, `loop_count`, `modified_files`, `agent_transcript_path` |
| `afterAgentThought` | `text`, `duration_ms` |
| `afterAgentResponse`, `stop` | `text`; `status`, `loop_count`; `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens` |
| `preCompact` | `trigger`, `context_usage_percent`, `context_tokens`, `context_window_size`, `message_count`, `messages_to_compact`, `is_first_compaction` |

Kept if a recording has them, since a reader would tie a sub-agent to its
parent with them, and in no payload written by hand, since no page names
them: `parent_conversation_id`, `parent_tool_call_id`, `agent_id` and
`agent_type` on a sub-agent's own hooks, and `parent_conversation_id`,
`tool_call_id` and `child_conversation_id` on `subagentStop`.

What stays of a value:

- An id, a state, a version, a model's name, the name of a built-in tool, a
  number and a flag stay as they are.
- A path stays when it is the workspace or `notes.txt` in it, with
  `/home/user/project`, `c:/project` or `/c:/project` for the workspace. Any
  other is `[path: 43 characters]`.
- `user_email` is `user@example.com`.
- The name of an MCP server or of its tool, how the server is reached, and a
  sub-agent type that is not Cursor's own become placeholders with their
  length, `[name: 7 characters]`: which ones a person has is theirs. When
  Cursor repeats a server's name as its command, the two stay equal.
- Of what goes into a built-in tool and comes out of it, the names, numbers
  and flags stay. In a `Task` the `agentId`, `status`, `model` and
  `subagent_type` stay too.
- Of what goes into an MCP tool and comes out of it nothing stays but whether
  it was an object or a text and the number of its members or characters,
  `[not listed: object of 3]` or `[not listed: 52 characters]`, since there the
  names can be data as well. The scenarios written by hand, whose servers are
  made up, show both.
- A field that is not in the table keeps its name, and its value becomes
  `[not listed: 12 characters]`, `[not listed: number]`, `[not listed: flag]`,
  `[not listed: list of 2]` or `[not listed: object of 3]`: a recording shows
  what is new and not what it says.
- Every other text is a placeholder with what was there and its length in
  characters: `[prompt: 8 characters]`. The kinds are `prompt`, `model text`,
  `tool output`, `error`, `path`, `id`, `name` and `server address`.

The texts that stay:

| Text | Where | Why |
|---|---|---|
| `Create notes.txt with the word hello, then read it back.`; `Use a subagent to list the files here and report what it returned.`; `Start a background subagent that counts the files here, and tell me a joke meanwhile.`; `Say café`; `Call one tool of one of your MCP servers.`; `Count slowly to 200` | everywhere | the prompts the recorder asks for. A mapping reports them first and tells the turns apart by them, and an accent that arrives broken shows as a placeholder |
| the replies, tool arguments, results and error messages in `written` of that package | the scenarios written by hand | nobody said them: they were made up for the scenario. A recording keeps none |

When a reader starts to take another field, or a test needs another text, add
it to the package with its reason and to this section.
