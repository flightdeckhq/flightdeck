# Tools for testing the plugin against a real Claude Code

## claude-sandbox.sh

Every run of a real Claude Code for this repository goes through this
script. It runs a command with an isolated copy, on Linux and macOS:

```bash
plugin/tests/tools/claude-sandbox.sh [--server <url> --token <token>] <claude binary> -- <command...>
```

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
