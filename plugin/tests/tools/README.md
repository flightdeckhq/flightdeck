# Tools for testing the plugin against a real Claude Code

- [A new Claude Code version](#a-new-claude-code-version): the steps to bring
  the recorded fixtures up to date.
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

2. **Record the hooks.** About thirty-five short model calls:

   ```bash
   "$sandbox" "$binary" -- env FD_RECORD_PYTHON=/path/to/python-with-mcp \
     node "$repo/plugin/tests/tools/hook-recorder/record-scenarios.mjs"
   ```

   It runs each scenario with only the recorder plugin loaded and writes
   `plugin/tests/fixtures/claude-code-<version>/`:

   - `hooks.jsonl`: every hook payload, with the scenario's name, the hook's
     start time, the Claude Code variables the plugin reads and any other
     `<NAME>_PLUGIN_ROOT`;
   - `transcripts/`: the sessions' transcripts. Turns are kept whole; of any
     other record only its type and its place in the chain is
     (`"omitted": true`), because Claude Code also writes down the tools on
     offer, your connectors and account context. The signatures of thinking
     blocks are emptied: some hold the id of your API organization;
   - `timings.jsonl`: for each `SubagentStop` and `Interrupt`, the shape of
     the records at the end of the transcript when the hook started
     (`before`) and of those written in the next 3 seconds (`after`), in
     milliseconds from the hook's start. The plugin waits for the transcript
     in these two hooks, and its waits rest on these numbers.

   Machine paths are replaced. When a user name, host name, email address,
   home path or API key is still in the recording, it names them and writes
   nothing. `env FD_RECORD_ONLY="<scenario>"` runs one scenario and prints
   the recording instead.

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
