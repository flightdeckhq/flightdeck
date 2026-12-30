# Security Policy

## Supported Versions

Flightdeck is pre-1.0 and self-hosted. Security fixes are applied to the
latest released minor version only.

| Version | Supported |
| ------- | --------- |
| The minor version of the [latest release](https://github.com/flightdeckhq/flightdeck/releases/latest) | Yes |
| Any older minor version | No |

## Reporting a Vulnerability

Please report suspected security vulnerabilities **privately**. Do not open a
public issue for a suspected vulnerability.

Use GitHub's private vulnerability reporting: open the repository's
**Security** tab and choose **Report a vulnerability**
(<https://github.com/flightdeckhq/flightdeck/security/advisories/new>).

Please include:

- A description of the issue and its impact.
- Steps to reproduce, ideally a minimal proof of concept.
- The affected component (`sensor`, `ingestion`, `api`, `workers`,
  `dashboard`, or `plugin`) and version.

We aim to acknowledge reports within 5 business days and to share a
remediation timeline after triage. We appreciate coordinated disclosure:
please allow up to 90 days for a fix to ship before disclosing publicly.

## Scope

Flightdeck's capture posture is privacy-sensitive: when `capture_prompts` is
disabled the system stores only metadata (token counts, model names, latency,
tool names) and never message content. When it is enabled, requests and responses
are stored whole, except for the credentials of an MCP server that a request
names for the provider to connect to: the sensor replaces its tokens and header
values and drops the user-info and query of its URL. The following are especially
in scope:

- Prompt or message content being stored or logged while capture is disabled,
  or content from an OpenTelemetry source on a server that runs with
  `--otlp-content off`.
- Authentication or authorization bypass on the ingestion or query API.
- SQL injection, secret exposure, or credential leakage, the credentials of such
  an MCP server in stored content included.
- Sensor behavior that could exfiltrate captured content to an unintended
  destination.

The Claude Code plugin of v0.11.0 and earlier still sends what tools are called
with when `FLIGHTDECK_CAPTURE_PROMPTS=false`. A server of v0.12.0 or later
stores none of it with the run, but every event passes through the message bus's
file, where it stays until the age limit (72 hours by default). Update the
plugin to v0.12.0 or later (`claude plugin update
flightdeck@flightdeck-plugins`, then restart Claude Code); updating the server
alone does not stop it.

The sensor of v0.12.1 and earlier stores the credentials of an MCP server that a
request names, when capture is enabled. Updating the sensor stops it; what was
stored stays in the database and its backups, readable by everyone who may read
prompts. If your requests named such a server, replace its credentials.

## Content from OpenTelemetry sources

The exporter declares whether its content is captured, and for Claude Code a
repository's settings can make that declaration. From v0.12.0 on the server's
operator can rule it out: with `--otlp-content off`
(`FLIGHTDECK_OTLP_CONTENT=off`) no content that arrives over OpenTelemetry is
stored, and nothing a client sends changes that. Its limits:

- It does not cover the sensor or the plugin, which have capture settings of
  their own.
- Content stored before stays in the database, and events already accepted stay
  in the message bus's file until its age limit (72 hours by default).
- Homebrew's own service (`brew services`) cannot take the setting. Use
  `flightdeck service install --no-brew --otlp-content off`.
- `flightdeck service install` keeps only the flags it is given, so repeat
  `--otlp-content off` each time you run it.

[guides/opentelemetry.md](guides/opentelemetry.md#storing-no-content-from-opentelemetry)
has the details.
