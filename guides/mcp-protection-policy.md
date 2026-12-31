# MCP Protection Policy

The operator's view of the policy: what it gates, how it resolves and how it is configured. [ARCHITECTURE.md](../ARCHITECTURE.md) ("MCP Protection Policy") has the data model, the API and the enforcement protocol.

Flightdeck can gate which MCP servers your agents are allowed to talk to. The policy lives in the control plane, applies per flavor, and is enforced inside the sensor and the Claude Code plugin without changing the wire path.

## Why this exists

MCP servers are external code your agents call. A misconfigured `.mcp.json`, a typo'd hostname, a colleague's experimental server, or a substituted binary all reach the agent the same way: as a server entry the agent dials at session start. The MCP Protection Policy is the fence around that.

## Scope and resolution

The policy lives at two scopes: one **global** policy carrying the mode (allowlist or blocklist) plus a list of entries, and zero or more **per-flavor** policies carrying allow / deny entry deltas against the global.

On install, Flightdeck auto-creates an empty global policy in `blocklist` mode with zero entries (fully permissive by default). No operator action is required for MCP traffic to keep flowing on a fresh deployment; locking down a flavor is opt-in.

Per-server resolution: most-specific scope wins. If the per-flavor policy has an entry for the URL, use it; else if the global policy has an entry, use it; else apply the global mode default (allowlist blocks unknown, blocklist allows unknown).

Server identity is the canonical URL (or stdio command): entries match on it whatever name the server reports, and when a scope has several entries for one URL the most restrictive wins. The one exception is a deny entry for a reported name, below, which can only add a refusal or a warning. The name is the display label and tamper-evidence axis; the displayed fingerprint is `sha256(address + 0x00 + name)`, the address as events show it: without a user name, a password or a query, and with `${NAME}` where it refers to an environment variable.

## Writing an entry's address

Write a server's URL as `https://host/path`, or its command as the agent starts it (`npx -y my-mcp-server`). Small differences do not matter: the case of the host, the default port, a trailing dot, escaped characters, `..` in the path. A user name, a password, a query and a fragment are dropped, so one entry covers every key a URL is used with. Two things are kept as typed and shown to everyone who can read the policy, so put no credential there: the arguments of a command, and the default of a variable, the part after `:-` in `${BASE_URL:-https://host/path}`.

| Server | Entry |
|---|---|
| WebSocket | `wss://host/path` |
| IPv6 address | in brackets, `https://[::1]:8080/mcp` |
| International host name | in its `xn--` form, `https://xn--bcher-kva.example/mcp` for `bücher.example` |
| Address with an environment variable | the reference, `https://${MCP_HOST}/mcp` or `npx srv --region ${REGION:-eu}`. It is kept as typed, and stands for the variable's value on each agent's machine |
| In the agent's own process, or behind a transport that shows no address (sensor only) | `named://unidentified/<the name the server reports>` |

**An entry for a reported name** depends on what it says, since the sensor knows most servers by their URL or command and a server chooses the name it reports:

- A **deny** entry applies in the sensor to every server that reports the name, also one with a URL or a command, unless the flavor has an entry of its own for the name. If that server has an entry of its own too, the stricter of the two decides. A server that reports no name counts as `unnamed`.
- An **allow** entry allows only a server without a URL or a command. For any other, write the entry for its URL or command.
- A **flavor's** entry for the name comes before a global one, as for a URL. So a flavor's allow entry is its exception to a global deny entry for the same name: for that flavor the server's URL or command alone decides.
- In allowlist mode a **deny** entry set to warn does not let a server with a URL or a command through either: it needs an allow entry, or one set to warn, for its URL or command.

The Claude Code plugin does not use such entries. The name in Claude Code's configuration is not a reported one.

`named://` also takes `claude.ai`, `claude-code`, `litellm` and `openai` in the place of `unidentified`. No client reports a server under those names today, so such an entry can be saved and blocks nothing.

Flightdeck does not guess at a URL that programs read differently: one with a backslash, a missing slash, a host written with escapes or in Unicode, `127.1`. An entry with such a URL cannot be saved. An agent's server with one gets the strictest decision the policy holds: any deny entry for a URL applies to it, no allow entry does, and in allowlist mode the Claude Code plugin asks about it at every call. The refusal says how to write the URL. The same goes for a server's URL in which a variable in the user name or the password leads to another host than the one that is written after the `@`, whatever other variables the URL has.

### Entries saved with version 0.11 or earlier

They keep applying to the servers they name, also those for a `ws://` or `wss://` server, an IPv6 address (shown without its brackets, `https://::1:8080/mcp`) and a host in Unicode. There is nothing to migrate: an entry stays as it is stored until you type its address again, also when you change another entry of its policy. Four things to know:

- **Update the sensor and the Claude Code plugin together with the server.** Clients of version 0.11 do not recognise an entry you add or type again with the new server when it is for a WebSocket URL, has a `${NAME}` reference, or is spelled otherwise than the agent spells the URL (a trailing dot, for one), and their sensor not one for an IPv6 address. There a deny entry blocks nothing, and an allow entry lets nothing through. Until the agents are updated, leave such entries as they are.
- **An entry may hold a credential.** Version 0.11 kept the user name, the password and the query of a `wss://` URL and of an address that starts with a `${NAME}`, and replaced a `${NAME}` in a command with the value it had where the server ran. The API and the dashboard show that to everyone who can read the policy until the entry is typed again. Once the agents are updated, type it again without the credential: the dashboard's dialog opens with the stored text, and saving that unchanged keeps the credential. Then change the credential.
- **Some spellings are refused when you type them again:** an IPv6 address without its brackets, a host in Unicode, `127.1` and other short forms of an IPv4 address, an IPv6 zone (`%eth0`), a port over 65535, a backslash. Write the address as in the table; for `127.1`, write `127.0.0.1`. The message names the entry.
- **An agent's server whose own URL has one of these spellings**, brackets aside, is one Flightdeck does not guess at. A deny entry blocks it. For an allow entry to apply, correct the URL in the agent's configuration, with an international host in its `xn--` form.

**The preview** (Policies → MCP Protection, and `/v1/mcp-policies/resolve`) does not know an agent's environment variables. It finds an entry with a reference for the same text only, not for the value, and can say otherwise than the agent decides where the value matters. For a URL or a command it does not find a deny entry for the name the server reports either: there the preview, and the policy shown beside a server in a session's details, can say allow where the sensor refuses.

## Configuration

Operators create a flavor policy in the dashboard under **Policies → MCP Protection**. The Python sensor fetches the active policy at `init()` (synchronous, alongside the existing token-policy preflight). The Claude Code plugin fetches it at every `SessionStart`, which Claude Code also runs after a compaction and on a resume. When a later fetch fails, the session keeps the policy it has; a session that could not fetch one yet refuses nothing.

Per-call enforcement:

- **warn** decisions emit `policy_mcp_warn` and proceed.
- **block** decisions emit `policy_mcp_block`, flush the event queue, and raise `flightdeck.MCPPolicyBlocked`. Frameworks surface this as a tool-call failure to the agent's reasoning loop.

The sensor fetches the policy once, at `init()`, and keeps it for the whole session. A change applies to the sessions that start after it: restart an agent to have it apply now.
