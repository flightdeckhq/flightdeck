# Running real coding agents

`sandbox.py` starts a coding agent, or `flightdeck connect`, with none
of your settings, credentials or instructions. The recorders, the checks
that run the real agents and the playground scripts for them all go
through it, except the recorder of Claude Code. Linux and macOS.

## Which sandbox

| You want to run | Use |
|---|---|
| Codex CLI, OpenCode, Gemini CLI or Copilot CLI | `sandbox.py`, here |
| `flightdeck connect`, for any agent | `sandbox.py`, here. It runs `claude`, which is the stand-in (`scripts/fake-claude.sh`) here |
| A real Claude Code, with or without the plugin | `plugin/tests/tools/claude-sandbox.sh`, which runs a copy of a Claude Code binary you name |
| Claude Code, to record its telemetry | `tests/otlp/record_claude_code.py --claude <copy>`, which isolates each run itself |

The two sandboxes do not overlap: this one refuses the real Claude Code, and the
shell script knows no other agent. Both refuse port 4000, where your own
Flightdeck listens, and both use a throwaway home.

This one knows Claude Code by its name and by the paths its installers
use, links followed, whether it is the program or an argument
(`node <folder>/cli.js`, `node <folder>/cli`, `--require=<path>`). It does
not know a copy under another name in
another folder, so never hand it one.

## Use

With `tests/` on `sys.path`:

```python
from agents.sandbox import Sandbox
from agents.stub_model import StubModel, function_call, message

codex = "/path/to/node_modules/.bin/codex"
script = function_call("exec_command", {"cmd": "ls"}), message("ok")
with Sandbox({"codex": codex}) as box, StubModel(*script) as model:
    box.write_config(
        "codex",
        f"""
model = "stub-model"
model_provider = "stub"
[model_providers.stub]
name = "stub"
base_url = "{model.base_url}"
wire_api = "responses"
""",
    )
    result = box.run(["codex", "exec", "--skip-git-repo-check", "go"], timeout=60)
```

- Install an agent into a folder of its own and name the program:
  `npm install --prefix <folder> --ignore-scripts @openai/codex@<version>`.
- A provider key goes into `env` of the one run that needs it, never into
  an argument, which the sandbox refuses.
- `flightdeck connect <agent>` needs `--server` or `--port`. Without one,
  connect may fall back to port 4000.
- The working directory is a project root (an empty `.git`), so an agent
  that reads instruction files such as `AGENTS.md` from its project's root
  down finds none of yours. The sandbox is no file system jail: an agent
  that ignores that marker and looks in every folder above, or opens a path
  outside, still can. For such an agent give `base=` a folder outside your
  home. Copilot CLI is one: it offers the model the agents of every
  `.claude/agents` above the folder it works in, `~/.claude/agents` included.
- `Sandbox(..., home_name="a home")` gives a home whose path has a space,
  and `keep=True` leaves the folder behind
  (`~/.cache/flightdeck-agent-sandbox/run-*`).

The module's docstring lists what it guarantees.
`tests/integration/test_agent_sandbox.py` holds a test for each rule.

## The other files

- `stub_model.py`: a model provider that answers from a script of replies,
  over OpenAI's Responses API (`message`, `function_call`), its Chat
  Completions API (`chat_message`, `chat_calls`) or the Gemini API
  (`gemini_message`, `gemini_calls`, `gemini_error`; Gemini CLI finds it with
  `GOOGLE_GEMINI_BASE_URL` set to `root_url`). With `agents`, an agent and
  its sub-agents each follow a script. Another provider's API is added here,
  not in a second stub.
- `terminal.py`: runs an agent in a pseudo-terminal, types, and waits for
  what it draws.
- `record_opencode.py`: records what OpenCode gives a plugin
  (`tests/fixtures/agents/README.md`, which also has the rule for the texts of
  every coding agent's recording).
- `record_copilot.py`: records Copilot CLI's OpenTelemetry export
  (`tests/fixtures/otlp/README.md`) and its session log
  (`tests/fixtures/agents/README.md`), each with what its hooks read.
- `copilot_contract.py`: what a committed session log may hold. The recorder
  reduces a log with it, and a test holds the committed ones to it.
- `record_hook.py`: the hook command a recording registers with an agent.
  It writes down what the hook read and how much of the agent's own log was
  there, and can answer with a refusal or a stop, or fail.
- `probe_hook.py`: a hook that writes down what it can reach and whether a
  process it starts outlives it.

The recorded payloads are described in `tests/fixtures/otlp/README.md` and
`tests/fixtures/agents/README.md`.
