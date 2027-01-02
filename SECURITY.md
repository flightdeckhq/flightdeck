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
disabled the system stores only metadata (such as token counts, model names,
latency and tool names, and for MCP each server's name, version, capabilities,
address and instructions, and the names and addresses of what it offers) and never
message content. When it is enabled, requests and responses are stored whole,
except for the credentials an application gives to the tools its provider runs, such
as an MCP server's token, a search API's key or a container's secret for a domain,
and to the MCP servers it connects to itself: the sensor replaces their values, also
where later content repeats them, and drops the user-info and query of the URL such
a tool or server is reached at. The following are especially in scope:

- Prompt or message content being stored or logged while capture is disabled,
  or content from an OpenTelemetry source on a server that runs with
  `--otlp-content off`.
- Authentication or authorization bypass on the ingestion or query API.
- SQL injection, secret exposure, or credential leakage, the credentials of such
  a tool or server in what is stored included.
- Sensor behavior that could exfiltrate captured content to an unintended
  destination.

The Claude Code plugin of v0.11.0 and earlier still sends what tools are called
with when `FLIGHTDECK_CAPTURE_PROMPTS=false`. A server of v0.12.0 or later
stores none of it with the run, but every event passes through the message bus's
file, where it stays until the age limit (72 hours by default). Update the
plugin to v0.12.0 or later (`claude plugin update
flightdeck@flightdeck-plugins`, then restart Claude Code); updating the server
alone does not stop it.

The sensor of v0.12.1 and earlier stores the credentials a request gives to the
tools its provider runs, when capture is enabled. v0.12.2 takes them out of the
stored request and of the error of a call the provider refused. Releases after
v0.12.2 also take them out of later content that repeats them, for example when the
text of such an error is put into a later call, and do the same for what an
application connects to an MCP server with: the password and query of its URL, and
the headers, cookies and token of its HTTP client. Some are still stored, such as a
key in the path of the URL, one among the plain `env` values of a Gemini
interaction's environment, and those of an MCP session opened before `patch()`; the
sensor's README lists them under Known limitations.

With capture disabled too, the sensor of v0.5.0 to v0.12.2 stores what an
application connects to an MCP server with where that server repeats it in the
addresses of its resources, its instructions, its version or its capabilities: in
the events about the server and in the session's list of MCP servers. Releases
after v0.12.2 take it out of both for the connections the sensor can read, which an
MCP session opened before `patch()` is not. A server that puts it into its own name,
or into that of a tool or a prompt, has it stored by every version.

The address of an MCP server started by a command is its command line, arguments
included, and it is stored with capture disabled too. The sensor and the plugins of
v0.12.2 and earlier store a credential among the arguments with it, and the policy
an entry as it was typed. Updating the server alone does not stop the first.
Releases after v0.12.2 write `<redacted>` in its place: for the value of a header
(`--header`, `-H`), of an option or a variable whose name says credential
(`--token`, `--api-key=`, `API_KEY=`), and for the user-info, the query's values and
the fragment of a URL. An argument with a space in it, such as a line for a shell
(`sh -c "..."`), they do not read: when it seems to hold a credential, they store the
program alone. Still stored is one that cannot be told from other arguments: one that
stands by itself, in a URL's path, after an option whose name does not say so, or
inside a larger value without a space, such as JSON. Put such a credential into the
server's `env`, which is not sent.

Runs of agent frameworks that a server of v0.9.0 to v0.12.1 received over
OpenTelemetry, with their content captured, can hold the credentials of a
provider's tools too, in the text of a provider's error that quoted the request;
updating the server stops that for the errors it recognises.

An update does not change what is stored already. It stays in the database and its
backups, readable by everyone who may read prompts, and what was stored with
capture disabled by everyone who may read sessions. If your requests or the command
line of an MCP server held such credentials, or a server repeated one, replace them.
An entry of the MCP policy that holds one keeps it until it is typed again, which has
to come first: see
[guides/mcp-protection-policy.md](guides/mcp-protection-policy.md#entries-saved-with-a-credential-in-a-command).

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
