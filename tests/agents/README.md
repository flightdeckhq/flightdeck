# Running real coding agents

`sandbox.py` starts a coding agent, or `flightdeck connect`, with nothing
of yours in reach. The recorders, the checks that run the real agents and
the playground scripts for them all go through it. Linux and macOS.

## Which sandbox

| You want to run | Use |
|---|---|
| Codex CLI, OpenCode, Gemini CLI or Copilot CLI | `sandbox.py`, here |
| `flightdeck connect`, for any agent | `sandbox.py`, here. It runs `claude`, which is the stand-in (`scripts/fake-claude.sh`) here |
| A real Claude Code, with or without the plugin | `plugin/tests/tools/claude-sandbox.sh`, which runs a copy of a Claude Code binary you name |

The two do not overlap: this one refuses the real Claude Code under any
name, and the shell script knows no other agent. Both refuse port 4000,
where your own Flightdeck listens, and both use a throwaway home.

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
- `flightdeck connect <agent>` needs `--server`. Without it, connect may
  fall back to port 4000.
- `Sandbox(..., home_name="a home")` gives a home whose path has a space,
  and `keep=True` leaves the folder behind
  (`~/.cache/flightdeck-agent-sandbox/run-*`).

The module's docstring lists what it guarantees.
`tests/integration/test_agent_sandbox.py` holds a test for each rule.

## The other files

- `stub_model.py`: a model provider that answers from a script of replies,
  over OpenAI's Responses API. Another provider's API is added here, not
  in a second stub.
- `record_hook.py`: the hook command a recording registers with an agent.
  It writes down what the hook read, and can answer with a refusal.

The recorded payloads are described in `tests/fixtures/otlp/README.md` and
`tests/fixtures/agents/README.md`.
