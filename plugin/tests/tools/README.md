# Tools for testing the plugin against a real Claude Code

- [A new Claude Code version](#a-new-claude-code-version): the steps to bring
  the recorded fixtures up to date.
- [What a committed recording holds](#what-a-committed-recording-holds): the
  fields and texts that stay, and how to add one.
- [claude-sandbox.sh](#claude-sandboxsh): the script every one of them that
  runs Claude Code goes through.

## A new Claude Code version

From the root of the checkout, with `ANTHROPIC_API_KEY` set for the steps
that call a model:

```bash
repo=$PWD
sandbox=$repo/plugin/tests/tools/claude-sandbox.sh
binary=~/.local/share/claude/versions/<version>
```

1. **Compare the hook types.** No model call, and no Claude Code runs:

   ```bash
   node plugin/tests/tools/hook-types/diff.mjs <old version> <new version>
   ```

   It downloads the two Agent SDK packages that bundle those versions and
   prints the hook inputs and outputs that were added, removed or changed.
   Do not commit any of its output: the SDK's licence reserves all rights.
   For a new hook or field worth pinning, add it to
   `hook-recorder/hooks/hooks.json` or a scenario to
   `hook-recorder/record-scenarios.mjs`.

2. **Record the hooks.** About fifty model calls:

   ```bash
   "$sandbox" "$binary" -- env FD_RECORD_PYTHON=/path/to/python-with-mcp \
     node "$repo/plugin/tests/tools/hook-recorder/record-scenarios.mjs"
   ```

   It runs each scenario with only the recorder plugin loaded, reduces what
   it recorded ([below](#what-a-committed-recording-holds)), and writes
   `plugin/tests/fixtures/claude-code-<version>/`:

   - `hooks.jsonl`: every hook payload, with the scenario's name, the hook's
     start time, the Claude Code variables the plugin reads and any other
     `<NAME>_PLUGIN_ROOT`;
   - `transcripts/`: the sessions' transcripts, with their sub-agents';
   - `timings.jsonl`: for each `SubagentStop` and `Interrupt`, the shape of
     the records at the end of the transcript when the hook started
     (`before`) and of those written in the next 3 seconds (`after`), in
     milliseconds from the hook's start. The plugin waits for the transcript
     in these two hooks, and its waits rest on these numbers.

   The raw recording is in two temporary places. The hook payloads and
   timings are in the recorder's own directory, which it deletes after each
   scenario. The transcripts, most of a session's text, are in the sandbox's
   configuration directory, which `claude-sandbox.sh` deletes when the whole
   run ends. If a process of the sandbox is still running 30 seconds later,
   the script leaves its scratch directory in place and prints the path:
   delete it yourself. The recorder's own directory, `fd-record-` and six
   characters, also stays when the recorder is stopped with Ctrl-C or
   killed; `rm -rf "${TMPDIR:-/tmp}"/fd-record-*` removes it.

   Machine paths are replaced. When a
   user name, host name, email address, home path or API key is still in the
   recording, it names them and writes nothing.
   `env FD_RECORD_ONLY="<scenario>"` runs one scenario and prints the
   reduced recording instead.

3. **Record the plugin commands** that `flightdeck connect` runs. No model
   call; it installs the released plugin from GitHub into the sandbox:

   ```bash
   "$sandbox" "$binary" -- "$repo/scripts/record-claude-plugin-cli.sh"
   ```

   It prints what each command answered: exit status, stdout and stderr,
   with the sandbox's directory as `$SANDBOX`. Bring both stand-ins,
   `scripts/fake-claude.sh` and `internal/connect/fakeclaude/fakeclaude.go`,
   up to date with it, and the version they answer with (`standInVersion` in
   `internal/connect/claudecode_test.go`). Then compare the shell one, which
   answers the same script:

   ```bash
   state=$(mktemp -d)
   FAKE_CLAUDE_STATE=$state "$sandbox" "$repo/scripts/fake-claude.sh" -- \
     "$repo/scripts/record-claude-plugin-cli.sh"
   ```

   It refuses two commands the connector never runs (`plugin disable`, and
   adding a marketplace that does not exist), and its answers are shorter
   where its header says so. `go test ./internal/connect/...` then holds the
   Go one to the shell one.

4. **Replay the recording.** Add the version to
   `../hook_contract_recorded.test.mjs`, then run `make test-plugin`. Keep
   the recordings of older versions: users have those installed.

5. **Run the live suite**, which loads the plugin itself:

   ```bash
   "$sandbox" "$binary" -- env FLIGHTDECK_LIVE_CLAUDE=1 \
     node --test "$repo/plugin/tests/live_claude.test.mjs"
   ```

## What a committed recording holds

Structure and usage, not the text of a session: the fields the plugin reads,
a few more that a test asserts on, and a placeholder where each text was,
such as `[model text: 33 characters]`. Claude Code's own instructions, the
model's prose and the output of tools are in none.

`hook-recorder/contract.mjs` is the list, and the recorder writes nothing
else. `hook_recorder.test.mjs` fails when a committed file holds a field that
is not on it, or a text that is neither a placeholder nor listed; the message
names the line and the field, never the text.

### Transcript records

| Record | Fields |
|---|---|
| Every record | `type`, `subtype`, `uuid`, `parentUuid`, `logicalParentUuid`, `sessionId`, `promptId`, `timestamp` |
| Every record that is not cut down | also `agentId`, `isSidechain`, `version` |
| `user` | `isMeta`, `isCompactSummary`, `origin` (its `kind`), `toolCallEnded`, `message` (`role`, `content`) |
| `assistant` | `requestId`, `requestSessionId`, `requestedModel`, `effort`, `isApiErrorMessage`, `apiError`, `apiErrorStatus`, `message` (`id`, `role`, `model`, `stop_reason`, `usage`, `content`) |
| `usage` | `input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, `cache_creation` (`ephemeral_1h_input_tokens`), `output_tokens_details` (`thinking_tokens`), `server_tool_use` (`web_search_requests`, `web_fetch_requests`), `service_tier`, `speed`, `inference_geo` |
| A block of `content` | `type`, `text`, `id`, `name`, `input`, `tool_use_id`, `is_error`, `content`, `source` (`type`, `media_type`, `data`); `thinking` and `signature` are emptied: a signature can hold the id of an API organization |
| `system`, `compact_boundary` | `compactMetadata` (its `trigger`) |
| The outcome of a call Claude Code made for itself | `attachment` (`type`, `source`, `came`: `requestId`, `stop_reason`, `usage`) |
| The request of one | cut down, with `attachment` (`type`, `source`, `sent`: `model`, `output_config` with its `effort`, `from` with the `agentId` of each of its `runs`) |
| Any other | cut down, with the `type` of its `attachment` |

A record that is cut down says so (`omitted`). A record with no `uuid` is
left out. The plugin passes a content block on whole; Claude Code puts more
in one than the fields above.

Of a sub-agent's `.meta.json`: `agentType`, `toolUseId`, `isFork`.

### Hooks

A line of `hooks.jsonl` is `scenario`, `at`, `env` and `input`. Of the payload:

- which hook and session: `hook_event_name`, `event`, `session_id`,
  `prompt_id`, `transcript_path`, `cwd`, `permission_mode`, `model`,
  `version`, `source`, `reason`, `agent_id`, `agent_type`,
  `agent_transcript_path`, `subagent_type`, `subagent`, `subagent_id`, `id`;
- the marks of another program: `cursor_version`, `hookEventName`;
- tools: `tool_name`, `tool`, `tool_use` (its `name`), `tool_use_id`,
  `mcp_server` (`name`, `source`), `tool_input`, `tool_response`,
  `duration_ms`, `is_interrupt`, `error`, `error_details`. `error` is a text
  but on `StopFailure`, where it is one of Claude Code's codes;
- turns: `prompt`, `last_assistant_message`;
- signals: `trigger`, `custom_instructions`, `compact_summary`, `from_model`,
  `to_model`, `requested_model`, `context_tokens`, `prompt_cache_warm`,
  `cache_ttl`, `estimated_cache_write_usd`, `pricing`, `notification_type`,
  `message`, `title`, `expansion_type`, `command_name`, `command_source`,
  `command_args`, `invoked_by`, `task_id`, `teammate_name`, `task_subject`,
  `task_description`, `old_cwd`, `new_cwd`, `directory`, `file_path`,
  `mcp_server_name`, `mode`, `elicitation_id`, `action`, `url`,
  `requested_schema`, `content`, `via`;
- not read by the plugin, but asserted by a test: `attachments` (`type`,
  `media_type`, `file_path`) and `context_window` (`context_window_size`).

`timings.jsonl` holds no text to begin with: `scenario`, `hook`,
`session_id`, `agent_id`, `transcript`, `started_at`, `watched_ms`, and in
`before` and `after`, of each record, `type`, `kind`, `blocks`,
`interrupt_marker`, `message_id`, `stop_reason`, `stamped_ms`, `seen_ms`.

### Texts

A placeholder names what was there and its length in characters, without the
white space around it, which stays. In a tool's input and response, which the
plugin passes on whole, every field stays, and its numbers and flags. Two
texts of one kind and length get the same placeholder, so a test that has to
tell two apart must check first that they differ.

What stays as it was:

- the prompts the recorder sends (`PROMPTS`) and its scenarios' names;
- the exact texts a test asserts on (`ASSERTED_TEXTS`, each with its test);
- the start of a text by which the plugin or a test knows it (`MARKERS`); a
  placeholder follows for the rest:
  - an interrupted turn:
    `^\[Request interrupted by user(?: for tool use)?\]`,
    `^\[Request interrupted`
  - the demand for a hand-back: `^\[handback-send-enforce\]`
  - a failure Claude Code only words: `^prompt is too long`,
    `^you've hit your (?:[a-z]+ ){0,3}?limit`,
    `^api error: usage credits required`, and in an error the HTTP status that
    leads it, `^[1-5]\d\d\b`
  - the record of a `/compact` command:
    `^<command-name>\/compact<\/command-name>`

  The usage limit's start allows three words before "limit", where the plugin
  allows any number, so that no longer run of prose stays. A message with
  more words there loses its start, and its replay gives another error type.

When the plugin starts to read another field, or to match another text, add
it to `contract.mjs` and to this list. The recordings of older versions do not
get it back: a test of the new field needs a new recording, or a record
written in the test. When a test can only assert on a text, add that text
with the test's name; assert on structure where that says as much.

## claude-sandbox.sh

Every run of a real Claude Code for this repository goes through this
script. It runs a command with an isolated copy, on Linux and macOS:

```bash
plugin/tests/tools/claude-sandbox.sh [--server <url> --token <token>] <claude binary> -- <command...>
```

It is for the real Claude Code only. Codex CLI, OpenCode, Gemini CLI,
Copilot CLI and `flightdeck connect` run in the agent sandbox instead, which
refuses the real Claude Code (`tests/agents/README.md` says when to use
which).

The binary is a file you name, never the `claude` on your `PATH`: one from
`npm pack @anthropic-ai/claude-code-linux-x64@<version>` (unpack it; the
binary is `package/claude`), or a file under
`~/.local/share/claude/versions/`. The script copies it. It refuses a
Windows executable.

The command runs in an empty directory, with

- the copy first on `PATH` as `claude`, and updates off;
- `HOME` and `CLAUDE_CONFIG_DIR` in a scratch directory, so no login,
  setting, plugin or history of yours is read or written;
- none of the `CLAUDE*`, `FLIGHTDECK_*`, `OTEL_*` and `XDG_*_HOME` variables
  of your shell, and no `BASH_ENV` or `ENV`, whose startup file could set
  them again. `ANTHROPIC_API_KEY` is kept, and is what `claude -p` uses, so
  model calls are billed to it.

Name files in the command by absolute path. The script exits with the
command's status, or with 2 when it refused to start. It deletes the
scratch directory once every process the command left behind is done (the
plugin's `SessionEnd` worker outlives Claude Code), so write what you want
to keep somewhere else.

### The server rule

With no server configured, the plugin reports to `http://localhost:4000`
with prompt capture on. That is your real Flightdeck. So the script always
sets `FLIGHTDECK_SERVER` and `FLIGHTDECK_TOKEN`, which win over the options
of a plugin installed inside the sandbox:

- by default, a port nothing listens on: nothing is recorded anywhere;
- with `--server` and `--token` (both or neither), the server you name,
  such as a second dev stack. Port 4000 is refused on every host.

A tool started inside the sandbox can clear these variables again. The
hook recorder does, and loads only the recorder plugin, which sends
nothing. The live suite (`../live_claude.test.mjs`) does, and names its own
capture server. **A new tool that loads the real plugin must keep the two
variables or set its own.**

### Example

One short run with the plugin of this checkout, listing how each of its
hooks ended:

```bash
repo=$PWD
plugin/tests/tools/claude-sandbox.sh ~/.local/share/claude/versions/<version> -- \
  timeout 180 claude -p 'Run `echo hi` with the Bash tool, then reply with one word.' \
    --model claude-haiku-5-5 --plugin-dir "$repo/plugin" --setting-sources project \
    --allowedTools 'Bash(echo:*)' \
    --output-format stream-json --verbose --include-hook-events < /dev/null |
  grep '"hook_response"'
```

No line may say `"outcome":"error"`. `"cancelled"` on `Stop` is expected:
a `claude -p` run ends the asynchronous hooks still running when it exits.
