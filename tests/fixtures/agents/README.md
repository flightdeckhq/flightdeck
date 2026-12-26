# Payloads of coding agents that do not export OpenTelemetry

One directory per agent, version and scenario:
`<agent>-<version>/<scenario>/`, where `<agent>` is the name
`flightdeck connect` uses. An agent whose own OpenTelemetry export is
mapped is in `tests/fixtures/otlp/` instead, with its hooks' payloads
beside the requests of the same run.

## The manifest

Every scenario of a coding agent, in either tree, has a `manifest.json`:

| Key | Meaning |
|---|---|
| `scenario`, `about` | the directory's name, and what it shows |
| `agent`, `version` | together the parent directory's name |
| `system` | where it ran, for example `Linux x86_64` |
| `commands` | the commands, each a list of words |
| `content` | whether prompts and answers were sent: `true` or `false` |
| `source` | where the payloads come from, below |
| `requests`, `hooks`, `files` | lists of `{"file": ...}`: OTLP requests, what the agent's hooks read, anything else. Together they name every file of the scenario |

| `source` | Meaning | Also needs |
|---|---|---|
| `recorded` | this repository's recorder ran the real program | |
| `edited recording` | recorded requests changed by hand, for what no recording shows | `edited_from` (the scenarios), `edits` |
| `third-party capture` | somebody else recorded it | `project`, `licence` |
| `written from source` | nobody recorded it; it was written from the agent's code or documentation | `written_from` |

**Only a `recorded` scenario lets a guide or the changelog call a
behaviour supported.**

`tests/otlp/fixture_checks.py` checks every file and manifest of both
trees. `tests/integration/test_otlp_fixtures.py` runs it.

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
`[dropped by the recorder]` stands for OpenCode's own words to the model (its
system prompts, and what it says of a sub-agent at work) and for the history
in the hook of a model call; of the tools in that hook only the names are
kept. The recordings `mcp-asked`, `mcp-asked-rejected`, `mcp-cut-short`,
`subagent` of 2.0.32, `subagent-nested`, `subagent-twice` and
`subagent-stopped` are made so; the others were made before and hold them.

Not recorded: a login with a plan, OpenCode Desktop, `session.generate`, a
session that is forked.
