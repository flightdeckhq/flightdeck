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
| `third-party capture` | somebody else recorded it | `project`, `licence` |
| `written from source` | nobody recorded it; it was written from the agent's code or documentation | `written_from` |

**Only a `recorded` scenario lets a guide or the changelog call a
behaviour supported.**

`tests/otlp/fixture_checks.py` checks every file and manifest of both
trees. `tests/integration/test_otlp_fixtures.py` runs it.
