# Changelog

All notable changes to Flightdeck are documented here.

## Unreleased

## v0.12.2 — 2026-12-31

Security fixes for stored credentials, for logs and for MCP policies, and
fixes for the sensor, the Claude Code plugin, the server and the dashboard.
Upgrade the sensor if you capture prompts and your agents give credentials
to tools their provider runs, such as the token of a hosted MCP server: they
were stored with the calls. Upgrade it with capture off too: an error's
text, which can quote a prompt, could reach the application's log, and that
of a failed custom directive was stored. Upgrade the server if such agents
report over OpenTelemetry with capture on: a provider's error that quoted
the credentials was stored. Upgrade the Claude Code plugin if you block MCP
servers with a policy: an outage could switch the policy off in a running
session. Upgrade the sensor, too, if a policy blocks or allowlists MCP
servers for agents that use it: since v0.5.0 a blocked server could be
reached, and no policy event recorded it. Compared with v0.12.1 the database
schema is unchanged and no event field, endpoint or setting is added or
removed, but `<redacted>` is stored in place of such a credential in the
request that gives it and, for OpenTelemetry runs, of a provider's error
that the server recognises; the result of a custom directive whose handler
raised an exception names the exception's class only; an MCP policy event of
the sensor can have the new `originating_call_context` value
`other_request`; the sensor matches a policy entry for
`named://unidentified/<name>` differently (see the upgrade notes); and the
query API answers 400 for an id that is not a UUID in the form with hyphens.

**Upgrade notes**

- **Replace the credentials that stored calls may hold.** With prompt
  capture on, what your agents gave to tools their provider runs, such as a
  hosted MCP server's token or a search API's key, was stored with the
  calls, and the database and its backups keep it. Update first, then
  replace them: updating stops that, the sensor for the calls it reports and
  the server for runs that arrive over OpenTelemetry, except in cases such
  as those that Security names as still stored, and it clears nothing. The
  full lists are in the sensor's README ("Not covered") and, for runs
  received over OpenTelemetry, in `guides/opentelemetry.md`. Under Security
  is what was stored and since which release, with statements that clear the
  old rows of OpenTelemetry runs.
- **If a policy blocks or allowlists MCP servers for agents that use the
  sensor, expect it to apply in more places.** The new sensor recognises
  servers, and checks requests, that the policy missed before: an agent that
  got by on a blocked server now gets `MCPPolicyBlocked`, and a server
  allowlisted by its URL or command is no longer refused because the sensor
  did not know it. Look at past sessions too: the first entry under Security
  says how to find those whose server went unrecognised. Requests that were
  not checked left no trace.

  **Entries for `named://unidentified/<name>`: check them before you update
  the sensor.** Versions 0.12.0 and 0.12.1 showed servers under such an
  address that the sensor now knows by their URL or command.
  - *Deny entries keep blocking* and there is nothing you have to do first.
    They now apply to every server that reports the name, so if you run
    another server under the same name that agents may use, replace the
    entry with one for the URL or command of the server you mean, once all
    agents are updated and show it under that address. A flavor's allow
    entry for the name stays its exception to a global deny entry for the
    same name.
  - *Allow entries no longer let a server past an allowlist* when its URL or
    command is known, nor past a deny entry for that URL or command. In
    allowlist mode add an allow entry for the server's URL
    (`https://host/path`) or command first; it takes nothing away from
    agents that run an older sensor. Otherwise the server is refused after
    the update, with a `policy_mcp_block` event that shows the URL or
    command to allow. In allowlist mode the same goes for a deny entry set
    to warn: add one, also set to warn, for the URL or command.
  - *Afterwards,* when all agents run the new sensor and the server appears
    under its URL or command in their sessions, replace a deny entry for its
    name by one for the URL or command, and remove an allow entry for its
    name: a server can change the name it reports. The order matters in one
    case. If a flavor's allow entry for the name is its exception to a
    global deny entry, first give the flavor an allow entry for the URL or
    command, then replace the global entry, and remove the flavor's entry
    for the name last. Keep an entry for a name whose server still appears
    as `named://unidentified/<name>`: one in the agent's own process, or one
    on a connection the sensor cannot recognise (sensor/README.md lists
    them).
- **Update each part you use.** The sensor's fixes come with `pip install -U
  flightdeck-sensor`, and the plugin's with `claude plugin update
  flightdeck@flightdeck-plugins` and a restart of Claude Code (marketplace
  installs do not update themselves); updating the server alone brings
  neither. The order does not matter: the server, the sensor and the plugin
  of this release each work with the others of v0.12.1.
- **A client of your own has to send ids in the form the API returns them
  in.** A session, agent, event, policy or token id that is not a UUID with
  its hyphens is now answered with a 400. On Postgres some requests took one
  without hyphens or in braces until now; on SQLite a malformed one mostly
  read as not found.
- **Coming from v0.12.0 or older, follow the upgrade notes of the releases
  in between too.** From v0.11.0 or older the first start of this release
  changes the database schema, so make a backup before it.

### Security

- **An MCP policy entry now applies to connections and requests it missed
  before.** Both gaps exist since v0.5.0, the first release with the MCP
  Protection Policy.

  **A server could go unrecognised.** The sensor missed its address, and
  then no entry for its URL or command matched: a server on the blocklist
  was allowed, without a policy event, and one on the allowlist was blocked.
  `mcp_block_on_uncertainty` did not help, since it is for a policy that
  could not be fetched. Affected were:
  - **mcp 2.x:** every connection through `streamable_http_client` or
    `sse_client`, also inside a framework. A server given to `mcp.Client` by
    its URL was not affected since v0.6.0.
  - **mcp 1.x and 2.x:** a transport function imported by name before
    `patch()`, as in a script with its imports at the top or in
    `langchain-mcp-adapters`; `from mcp import stdio_client`, which the
    OpenAI Agents SDK's `MCPServerStdio` uses; every server of a
    `ClientSessionGroup`; and an application that uses the SDK's
    `StreamableHTTPTransport` class itself.
  - **mcp 1.x:** the OpenAI Agents SDK's `MCPServerStreamableHttp` with
    `ignore_initialized_notification_failure`.

  **Some requests were not checked.** Tool calls, the lists of tools,
  resources and prompts, and reading a resource or a prompt were. On a
  blocked server your agent could still call a tool as a task
  (`session.experimental.call_tool_as_task`, mcp 1.x), list resource
  templates, ask for completions, subscribe to a resource, set the log
  level, and send a request it built itself with `send_request`. All of
  these are now refused, or reported with a warning, as the policy says.
  Their policy events have the new `originating_call_context` value
  `other_request` where none of the others fits. The handshake, `ping` and
  notifications are not held to the policy, so a session to a blocked server
  opens, and is refused at its first request.

  Where the sensor should know a server's address and does not, it logs a
  warning: one for each server; for sessions opened before `patch()`, one
  for all of them. Call the transport function after `patch()`: a session
  opened earlier is not identified, nor is an `sse_client(...)`,
  `stdio_client(...)` or `websocket_client(...)` object made earlier and
  entered later, for which nothing is logged. Nor is a connection through a
  transport that is not the SDK's, and nothing is logged for it either.
  **Until you upgrade:** on mcp 2.x connect with
  `mcp.Client("https://...")`, or stay on `mcp<2`, call `init()` and
  `patch()` before the first import of mcp and of any framework that uses
  it, and use none of `ClientSessionGroup`, `mcp.stdio_client`, the SDK's
  `StreamableHTTPTransport` class itself, the OpenAI Agents SDK's
  `MCPServerStdio`, and its `MCPServerStreamableHttp` with
  `ignore_initialized_notification_failure`. No setting closes the second
  gap: do not connect to a server you want blocked. **To see whether a
  session was affected by the first,** open it in the dashboard: in its MCP
  SERVERS panel an affected server has a dash for its transport (so has a
  server in the agent's own process), and from v0.12.0 the API gives its
  `server_url` as `named://unidentified/<name>`. After the upgrade such a
  server appears under its URL or command, and your entries for that start
  to apply. A deny entry you wrote for `named://unidentified/<name>` keeps
  applying, now to every server that reports the name; an allow entry for it
  no longer allows a server whose URL or command is known: see the upgrade
  notes. The second gap left no trace in the events.
- **The credentials a request gives to the tools its provider runs are no
  longer stored with that request.** With `capture_prompts` on, the sensor
  stored a request's tools as sent, and with them the credentials some tools
  need to reach something: an MCP server's token, header values and the
  password or key in its URL, an OpenAI container's `domain_secrets`, and
  the API keys and tokens of Gemini's Exa and Parallel search, Google Maps
  and external retrieval tools. Everyone who may read prompts could read
  them. This held in every release up to v0.12.1 (at least since v0.5.0) for
  OpenAI's `mcp` tool and containers, also through litellm and the OpenAI
  Agents SDK, and for the MCP servers and Google Maps keys given to
  Anthropic and Gemini through litellm; and from v0.12.0 on for Gemini's own
  SDK. Now each is stored as `<redacted>`, and the URL such a tool connects
  to without its user-info, query and fragment; the provider still gets them
  as you wrote them. An error that quotes the request is stored without them
  too; where the sensor cannot look into the arguments, for example when
  Anthropic's `mcp_servers` is a generator, only the error's class is
  stored. A key that is part of a URL's path is still stored, and so is one
  among the plain `env` values of a Gemini interaction's environment, which
  an answer can repeat. So is a credential that later content repeats, for
  example when a provider's error quotes it and the text of that error is
  put into a later call; some versions of the OpenAI Agents SDK do this by
  themselves for an agent used as a tool. Calls already stored keep the
  values: if your requests held such credentials, replace them.
- **Credentials that agent frameworks send over OpenTelemetry are no longer
  stored in a tool definition or in a provider's error that the server
  recognises.** With `flightdeck.capture_prompts=true`, runs of Pydantic AI,
  Strands Agents, the OpenAI Agents SDK and Google ADK were stored as
  exported (v0.9.0 to v0.12.1). When a model call failed and the provider's
  error quoted the request, that text, with an MCP server's token, header
  values or the password or key in its URL, was kept with the failed agent
  or tool, and for Strands also in the tool's result and the next call's
  messages. Everyone who may read prompts could read it. Now such a run
  shows its error class and `<redacted>` in place of the provider's text,
  and so does a tool's result, there and in later calls' messages, when it
  holds the sentence an SDK writes such a text in (`Error code: 400` and the
  like), even if the result was a good one. A tool's own error keeps its
  text, unless it was reported without an error class. Still stored: a
  refusal without such a sentence that a tool catches and returns, or that
  an error class of your own wraps, one a model repeats, and one that your
  application or a person puts into a prompt. The same credentials in a tool
  definition become `<redacted>`, and the server's URL loses its user-info,
  query and fragment, as the sensor does it. A key that is part of a URL's
  path is still stored. Runs already stored keep their text. If your agents
  give hosted tools credentials, replace those credentials: that is what
  ends the exposure, since backups hold the old rows too. To clear the old
  rows as well, make a backup, then run the statements below.

  Update the server first, and on SQLite stop Flightdeck. The backup will
  hold the old values too. Put a part of each credential where the two
  examples stand. Step 1 only lists. Step 2 clears the error text of every
  failed agent and tool of an OpenTelemetry framework run (a tool's own
  included) and what a failed sub-agent answered; it needs no credential.
  Step 3 empties, in calls of such runs, only the content fields that hold a
  part of a credential you name; the row and its other fields stay. Step 4
  lists what still holds a part, a sensor's or plugin's call included, and
  changes nothing. End with `ROLLBACK` to try them. Not reached: backups,
  the message bus's file (72 hours by default) and the space the old rows
  took, until you run `VACUUM FULL events, event_content` on Postgres or
  `VACUUM` on SQLite.

  <details>
  <summary>The statements for Postgres</summary>

  ```sql
  BEGIN;
  -- Part of each credential your agents gave a hosted tool: 8 or more letters and digits in a row.
  CREATE TEMP TABLE part (text text NOT NULL);
  INSERT INTO part VALUES ('PARTOFAKEY'), ('PARTOFATOKEN');

  -- 1. Look first. Errors and sub-agents' answers, which 2 clears; calls' content, field by field, which 3 clears.
  SELECT e.id, e.occurred_at, e.event_type, left(e.payload->'error'->>'message', 80) AS error,
         e.payload->>'state' = 'error' AND e.payload ? 'outgoing_message' AS answer_too
  FROM events e JOIN sessions s USING (session_id)
  WHERE s.client_type = 'otlp' AND e.event_type IN ('tool_call', 'session_end')
    AND (e.payload->'error'->>'message' NOT IN ('<redacted>', '<removed>')
         OR (e.payload->>'state' = 'error' AND e.payload ? 'outgoing_message'));
  SELECT c.event_id, f.field
  FROM event_content c JOIN sessions s USING (session_id)
  CROSS JOIN LATERAL (VALUES
    ('system_prompt', c.system_prompt),
    ('system_blocks', c.system_blocks::text),
    ('messages', c.messages::text),
    ('tools', c.tools::text),
    ('response', c.response::text),
    ('input', c.input::text),
    ('tool_input', c.tool_input::text),
    ('tool_output', c.tool_output::text),
    ('embedding_output', c.embedding_output::text)
  ) AS f(field, value)
  WHERE s.client_type = 'otlp' AND EXISTS (SELECT 1 FROM part p WHERE strpos(f.value, p.text) > 0);

  -- 2. The error text of failed agents and tools, and what a failed sub-agent answered.
  UPDATE events e SET payload = jsonb_set(e.payload, '{error,message}', '"<removed>"')
  FROM sessions s
  WHERE s.session_id = e.session_id AND s.client_type = 'otlp'
    AND e.event_type IN ('tool_call', 'session_end')
    AND e.payload->'error'->>'message' NOT IN ('<redacted>', '<removed>');
  UPDATE events e SET payload = e.payload - 'outgoing_message'
  FROM sessions s
  WHERE s.session_id = e.session_id AND s.client_type = 'otlp'
    AND e.event_type = 'session_end' AND e.payload->>'state' = 'error'
    AND e.payload ? 'outgoing_message';
  UPDATE events e SET payload = e.payload - 'outgoing_message' - 'incoming_message'
  FROM sessions s
  WHERE s.session_id = e.session_id AND s.client_type = 'otlp' AND EXISTS (SELECT 1 FROM part p
    WHERE strpos(concat(e.payload->'outgoing_message', e.payload->'incoming_message'), p.text) > 0);

  -- 3. The fields of a call's content that hold a part. The row's other fields stay.
  UPDATE event_content c SET system_prompt = NULL FROM sessions s
  WHERE s.session_id = c.session_id AND s.client_type = 'otlp'
    AND EXISTS (SELECT 1 FROM part p WHERE strpos(c.system_prompt, p.text) > 0);
  UPDATE event_content c SET system_blocks = NULL FROM sessions s
  WHERE s.session_id = c.session_id AND s.client_type = 'otlp'
    AND EXISTS (SELECT 1 FROM part p WHERE strpos(c.system_blocks::text, p.text) > 0);
  UPDATE event_content c SET messages = '[]' FROM sessions s
  WHERE s.session_id = c.session_id AND s.client_type = 'otlp'
    AND EXISTS (SELECT 1 FROM part p WHERE strpos(c.messages::text, p.text) > 0);
  UPDATE event_content c SET tools = NULL FROM sessions s
  WHERE s.session_id = c.session_id AND s.client_type = 'otlp'
    AND EXISTS (SELECT 1 FROM part p WHERE strpos(c.tools::text, p.text) > 0);
  UPDATE event_content c SET response = '{}' FROM sessions s
  WHERE s.session_id = c.session_id AND s.client_type = 'otlp'
    AND EXISTS (SELECT 1 FROM part p WHERE strpos(c.response::text, p.text) > 0);
  UPDATE event_content c SET tool_input = NULL FROM sessions s
  WHERE s.session_id = c.session_id AND s.client_type = 'otlp'
    AND EXISTS (SELECT 1 FROM part p WHERE strpos(c.tool_input::text, p.text) > 0);
  UPDATE event_content c SET tool_output = NULL FROM sessions s
  WHERE s.session_id = c.session_id AND s.client_type = 'otlp'
    AND EXISTS (SELECT 1 FROM part p WHERE strpos(c.tool_output::text, p.text) > 0);

  -- 4. What still holds a part, in any session: nothing, or a call another client stored.
  SELECT e.id, s.client_type, e.event_type FROM events e JOIN sessions s USING (session_id)
  WHERE EXISTS (SELECT 1 FROM part p WHERE strpos(e.payload::text, p.text) > 0);
  SELECT c.event_id, s.client_type FROM event_content c JOIN sessions s USING (session_id)
  WHERE EXISTS (SELECT 1 FROM part p WHERE strpos(concat(c.system_prompt, c.system_blocks, c.messages, c.tools, c.response, c.input, c.tool_input, c.tool_output, c.embedding_output), p.text) > 0);
  COMMIT;  -- or ROLLBACK;
  ```

  </details>

  <details>
  <summary>The statements for SQLite</summary>

  ```sql
  BEGIN;
  -- Part of each credential your agents gave a hosted tool: 8 or more letters and digits in a row.
  CREATE TEMP TABLE part (text TEXT NOT NULL);
  INSERT INTO part VALUES ('PARTOFAKEY'), ('PARTOFATOKEN');

  -- 1. Look first. Errors and sub-agents' answers, which 2 clears; calls' content, field by field, which 3 clears.
  SELECT e.id, e.occurred_at, e.event_type, substr(json_extract(e.payload, '$.error.message'), 1, 80) AS error,
         json_extract(e.payload, '$.state') = 'error' AND json_type(e.payload, '$.outgoing_message') IS NOT NULL AS answer_too
  FROM events e JOIN sessions s USING (session_id)
  WHERE s.client_type = 'otlp' AND e.event_type IN ('tool_call', 'session_end')
    AND (json_extract(e.payload, '$.error.message') NOT IN ('<redacted>', '<removed>')
         OR (json_extract(e.payload, '$.state') = 'error' AND json_type(e.payload, '$.outgoing_message') IS NOT NULL));
  SELECT f.event_id, f.field
  FROM (
    SELECT event_id, session_id, 'system_prompt' AS field, system_prompt AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'system_blocks' AS field, system_blocks AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'messages' AS field, messages AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'tools' AS field, tools AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'response' AS field, response AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'input' AS field, input AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'tool_input' AS field, tool_input AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'tool_output' AS field, tool_output AS value FROM event_content
    UNION ALL SELECT event_id, session_id, 'embedding_output' AS field, embedding_output AS value FROM event_content
  ) f JOIN sessions s USING (session_id)
  WHERE s.client_type = 'otlp' AND EXISTS (SELECT 1 FROM part p WHERE instr(f.value, p.text) > 0);

  -- 2. The error text of failed agents and tools, and what a failed sub-agent answered.
  UPDATE events SET payload = json_set(payload, '$.error.message', '<removed>')
  WHERE event_type IN ('tool_call', 'session_end')
    AND session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND json_extract(payload, '$.error.message') NOT IN ('<redacted>', '<removed>');
  UPDATE events SET payload = json_remove(payload, '$.outgoing_message')
  WHERE event_type = 'session_end'
    AND session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND json_extract(payload, '$.state') = 'error'
    AND json_type(payload, '$.outgoing_message') IS NOT NULL;
  UPDATE events SET payload = json_remove(payload, '$.outgoing_message', '$.incoming_message')
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(COALESCE(json_extract(payload, '$.outgoing_message'), '')
        || COALESCE(json_extract(payload, '$.incoming_message'), ''), p.text) > 0);

  -- 3. The fields of a call's content that hold a part. The row's other fields stay.
  UPDATE event_content SET system_prompt = NULL
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(system_prompt, p.text) > 0);
  UPDATE event_content SET system_blocks = NULL
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(system_blocks, p.text) > 0);
  UPDATE event_content SET messages = '[]'
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(messages, p.text) > 0);
  UPDATE event_content SET tools = NULL
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(tools, p.text) > 0);
  UPDATE event_content SET response = '{}'
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(response, p.text) > 0);
  UPDATE event_content SET tool_input = NULL
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(tool_input, p.text) > 0);
  UPDATE event_content SET tool_output = NULL
  WHERE session_id IN (SELECT session_id FROM sessions WHERE client_type = 'otlp')
    AND EXISTS (SELECT 1 FROM part p WHERE instr(tool_output, p.text) > 0);

  -- 4. What still holds a part, in any session: nothing, or a call another client stored.
  SELECT e.id, s.client_type, e.event_type FROM events e JOIN sessions s USING (session_id)
  WHERE EXISTS (SELECT 1 FROM part p WHERE instr(e.payload, p.text) > 0);
  SELECT c.event_id, s.client_type FROM event_content c JOIN sessions s USING (session_id)
  WHERE EXISTS (SELECT 1 FROM part p WHERE instr(COALESCE(c.system_prompt, '') || ' ' || COALESCE(c.system_blocks, '') || ' ' || COALESCE(c.messages, '') || ' ' || COALESCE(c.tools, '') || ' ' || COALESCE(c.response, '') || ' ' || COALESCE(c.input, '') || ' ' || COALESCE(c.tool_input, '') || ' ' || COALESCE(c.tool_output, '') || ' ' || COALESCE(c.embedding_output, ''), p.text) > 0);
  COMMIT;  -- or ROLLBACK;
  ```

  </details>
- **An outage no longer switches off the MCP policy of a running Claude Code
  session.** The plugin fetches the policy again after a compaction and on a
  resume. When the server could not be reached at that moment, or answered
  with an error, every MCP call was allowed, blocked servers included, until
  a later fetch succeeded, and nothing said so. The session now keeps the
  policy it has until a new one is fetched, and the plugin logs when it
  could not fetch one. A session that has never fetched a policy still
  refuses nothing.
- **A custom directive that fails no longer stores its exception's text.**
  The text of an exception your handler raised was stored with the event and
  shown in the dashboard, also with `capture_prompts` off, and it can quote
  your data. The event now has the exception's class name. What earlier
  versions stored stays in the database. To say more about a failure, return
  it from the handler.
- **The sensor's log never quotes your content.** When the sensor caught an
  error of its own it could log the error's text or a traceback, mostly at
  debug level, and both can hold a piece of a prompt, a tool's input or an
  answer, with `capture_prompts` off too. Such a line now says what failed,
  the kind of error and the place in the sensor's code, and nothing else.

### Changed

- **More of the sensor's own failures are warnings, and a repeated one does
  not fill the log.** A lost event, a child session, a call's content, or a
  policy that could not be fetched was a debug line and is now a warning;
  with the server unreachable, `init()` logs three more lines, one for each
  policy. The same line is a warning once, and then at most every ten
  minutes with the number of times it came in between; each `init()` starts
  afresh. So are the lines for a server that cannot be reached (four lines
  for every call before) and one that refuses the token (one line for every
  event before). The line for an unreachable server now says that the event
  is lost and that calls go on unreported, and it is logged under
  `FLIGHTDECK_UNAVAILABLE_POLICY=halt` too, there without the words on
  calls. "Event queue full" is unchanged: one warning for every dropped
  event.
- **Documentation only: what `FLIGHTDECK_UNAVAILABLE_POLICY=halt` does.**
  The setting works as it did. The sensor's README described it as "`halt`
  when the control plane is down", which can be read as stopping a running
  agent. It now says that `init()` raises `DirectiveError` when it cannot
  reach the server, and that no model call of an agent that is already
  running is refused.

### Fixed

- **An error inside the sensor before a request no longer stops your call.**
  If the sensor fails while it reads the arguments, estimates the tokens or
  prepares the report, the call goes to the provider as you made it, a
  warning says what the report lacks, and the call's tokens still count
  against the budget. Without an estimate, a call that would itself cross
  the limit goes out, and the next one is refused.
- **In a Claude Agent SDK run, one call that cannot be reported no longer
  takes the next one with it.** A run the sensor cannot observe at all now
  says so in a warning.
- **After a budget degrade, an error that `parse()` raises for an answer is
  reported with the model that was called.** It named the model the
  application had asked for.
- **After a budget degrade, every call is reported again.** When the policy
  was created after the session started, the server refused the `pre_call`
  of each later call, so it was missing from the session. The calls, their
  tokens and their cost were not affected.
- **A wrong control-plane address no longer switches MCP protection off
  without a word.** When the address answers 404 for the global MCP policy,
  `init()` now warns that MCP calls are not checked.
- **Sensor**: a process told to stop (SIGTERM) while its main thread was
  inside a log handler that did not return, for example on a full pipe,
  could ignore the signal for as long as the handler took and end without
  its `session_end`. The session's end is now sent before the sensor writes
  any log line. When the sensor was already waiting for that handler there
  is no `session_end`, but the process ends by the signal within 12 seconds,
  unless a custom directive's handler is running or a second line of the
  sensor's waits for the same handler: then it ends when one of them is
  done.
- **An MCP policy is fetched although `FLIGHTDECK_API_URL` holds
  credentials, a query or a fragment.** The Claude Code plugin drops them,
  as it does from `FLIGHTDECK_SERVER`; before, the fetch always failed and
  no policy applied.
- **A Claude Code session whose first hook is killed is still recorded.** A
  hook stopped at the wrong moment left the plugin without the session's id,
  and the server refused everything the session sent afterwards. Two hooks
  starting at the same instant could lose events the same way. A session
  already in that state is recorded again from its next hook.
- **A model call is no longer lost when the hook reporting it is killed.**
  The plugin could take the call for already sent.
- **A sub-agent whose last hook is killed is closed.** Its run stayed open
  until the server gave up on it.
- **A Stop sent to a Claude Code session holds even when the hook that
  receives it is killed right after.** The plugin now writes a Stop, or a
  budget notice, down before it does anything else. A Stop is still lost
  when the hook is killed before it has read the server's answer, or has
  given up waiting for it after two seconds; press Stop again. A session
  that stays open longer than a week also stays stopped.
- **A run is no longer shown as closed without its end.** The worker closed
  a session first and stored its `session_end` a moment later, so a
  dashboard or an API client could read a closed run with no close reason,
  and it stayed that way when the event could not be stored. Both are now
  stored together: if that fails, the run stays open until a retry succeeds.
  If every retry fails, it is shown as stale and then lost, and is closed as
  lost after the orphan timeout (24 hours by default). Runs that an earlier
  release already closed without storing their end stay as they are: closed,
  with no close reason.
- **On SQLite, directives that were never delivered no longer slow down
  every event.** A stop, warning or custom directive for a session that
  ended or went away stays pending, and each `POST /v1/events` read all of
  them; with 50,000 pending, a request took about 10 ms instead of 1 ms.
  Directives that were never delivered stay in the database and never
  expire. They no longer slow anything down, and one is still delivered if
  its session sends an event again.
- **An id that is not a UUID is answered with a 400 that names it.** On
  Postgres the query API answered 500 for a malformed session, agent, event,
  policy or token id in several requests, among them `GET
  /v1/sessions?agent_id=` and `GET /v1/sessions/{id}`; on SQLite it mostly
  answered as if nothing had been found. Both databases now answer 400. An
  id without hyphens or in braces, which only Postgres accepted, is refused
  too.
- **A request that the client cancelled no longer fills the server's log
  with errors.** Closing a dashboard page while it loads logged an error for
  each request it cut short. Only searches and the session and event lists
  were exempt. Real failures and requests that run out of time are still
  logged as errors.
- **The Agents page's figures no longer miss calls.** Tokens, latency,
  errors, sessions and cost stayed as they were when you left the page and
  came back, until you reloaded it; they are now fetched again on every
  return, with the old figures shown meanwhile. A call that arrived while an
  agent's figures were loading could also be missing from them; the page now
  asks for that agent's figures once more when the agent pauses.
- **The Prompts tab shows captured calls whose values have unexpected
  types.** In an Anthropic or OpenAI call, an object sent as a tool's name,
  description or parameter type, or a Responses output item of the type
  `constructor`, left only "This part could not be shown."; an object sent
  as a message's role or a token count read `[object Object]`. Each is now
  shown as its JSON. `messages` or `tools` sent as something other than a
  list were missing without a word, and are now shown as sent. JSON nested
  thousands of levels deep no longer fails the tab, and tool results nested
  that deep no longer crash the browser's tab.
- **A long text that holds JSON no longer freezes the dashboard.** Turning a
  prompt or a tool result that carries a large JSON document as text to its
  JSON view took 35 seconds for 400,000 characters, and the page did not
  answer meanwhile. It now takes a fraction of a second.

## v0.12.1 — 2026-12-30

Fixes for the sensor, the Claude Code plugin, the server and the dashboard.
Upgrade if your agents use litellm with prompt capture on (a call could fail
after the provider had answered), if you use the Claude Code plugin (a
session stopped by you or by a token policy could stay open, and a clock set
back could cost a session its first model calls), or if your server runs on
Postgres (open dashboards missed updates when it lost its database
connection). Compared with v0.12.0 the database schema is unchanged and no
event field, endpoint or setting is added or removed, but
`context.child_session` is now sent only for a Claude Code session that a
shell command of another one started, and `GET /v1/stream` closes with code
1012 when updates may have been missed.

**Upgrade notes**

- **Update each part you use.** The sensor's fixes come with `pip install -U
  flightdeck-sensor`, and the plugin's with `claude plugin update
  flightdeck@flightdeck-plugins` and a restart of Claude Code (marketplace
  installs do not update themselves); updating the server alone brings
  neither. The order does not matter: the server, the sensor and the plugin
  of this release each work with the others of v0.12.0.
- **A client of your own on `GET /v1/stream` has to reconnect.** On
  Postgres, a server that loses its database connection for live updates now
  closes every open stream with the WebSocket close code 1012, where the
  stream stayed open and missed updates without a sign. Connect again, then
  load again what you show. The dashboard does so by itself.
- **Coming from v0.11.0 or older, follow the upgrade notes of v0.12.0 too.**
  The first start of this release then changes the database schema, so make
  a backup before it.

### Fixed

- **A litellm call with `metadata` no longer fails after the provider has
  answered.** With `capture_prompts` on, the sensor could raise
  `RuntimeError: dictionary changed size during iteration` out of
  `litellm.completion`, because litellm adds to that dict from another
  thread. The same could happen when your own threads changed a call's
  arguments. What is captured is unchanged.
- **An error inside the sensor's own report no longer reaches your call.** A
  plain call that was not streamed raised it in place of the provider's
  answer. The call now returns its answer, the sensor logs one warning, and
  the call's tokens still count against the budget. In a Claude Agent SDK
  run a report the sensor could not make is now logged as a warning too,
  without the error's text.
- **A Claude Code session that Flightdeck stopped closes when its client
  exits.** A `claude -p` or Agent SDK client that exited right after a
  refused prompt left the session shown as active, then stale, sometimes
  without the stop's acknowledgement. The stop itself always held. The
  plugin now keeps a stop's events until the server has them, and sends what
  is left when the session ends.
- **`context.child_session` marks only a Claude Code session that a shell
  command of another one started.** It was true for every session. Sessions
  already stored keep the old value.
- **The Claude Code plugin no longer loses model calls when the machine's
  clock is set back.** A clock corrected backwards by a second or two just
  after a session started, as happens in virtual machines and WSL, made the
  plugin take the session's first calls for an earlier session's and never
  send them.
- **The dashboard catches up after the server loses its database connection
  for live updates.** On Postgres, when that connection dropped (a database
  restart or failover), open dashboards kept showing the fleet as it was and
  missed what happened until the server was listening again. The server now
  closes their live streams, and each dashboard reconnects and catches up,
  the Agents page's numbers and an agent's open swimlane included. A client
  of `GET /v1/stream` sees the WebSocket close code 1012. The server also
  lets go of a client that has stopped reading after ten seconds, instead of
  holding its connection open.
- **The dashboard no longer goes blank when something on it cannot be
  drawn.** A run or an event with a value in an unexpected shape now costs
  its own row, tab or panel, or at worst the page's content. What is missing
  says so and offers **Try again**; the navigation keeps working, and a
  drawer can still be closed.
- **GitHub releases show their release notes.** Since v0.9.0 the release
  pipeline published releases with an empty description. A release's page
  now carries its section of this changelog, and the pipeline fails when it
  does not.

## v0.12.0 — 2026-12-28

The sensor meters Gemini calls made through the google-genai SDK, the
Interactions API included, holds them to policies, and supports Python
3.15. Claude Agent SDK runs show what each tool did, how each turn ended
and the tokens the SDK's messages leave out, and Claude Code sessions
show interrupted turns, commands run by skills and the tokens of a
compaction. `flightdeck --otlp-content off` keeps content from
OpenTelemetry sources out of storage, the Fleet, Events and Analytics
pages load faster on a large database, and several fixes keep secrets and
captured text out of what the sensor and the Claude Code plugin send; the
upgrade notes say what older versions may have left on your server.

**Upgrade notes**

- **Make a backup before you upgrade.** The first start moves the database
  schema from version 37 to 40, and going back to v0.11.0 or older then
  takes a restore. On SQLite that start keeps a copy in `backups/` in the
  data dir by itself, unless the disk is short of space; for a copy on
  another disk, install the new release and run `flightdeck backup <file>`
  before its first start (v0.11.0 has no such command). On Postgres, run
  `pg_dump --no-owner -d '<database url>' > flightdeck.sql`. How to
  restore is in `guides/self-hosting.md`.
- **Update the sensor and the Claude Code plugin together with the
  server:** `pip install -U flightdeck-sensor`, and `claude plugin update
  flightdeck@flightdeck-plugins`, then restart Claude Code (marketplace
  installs do not update themselves). Those of v0.11.0 keep working, but
  they do not match every MCP policy entry that you add, or type again, on
  the new server: not one for a `ws://` or `wss://` server, not one with a
  `${VAR}` reference, in the sensor not one for an IPv6 address in
  brackets, and not always one spelled otherwise than the agent spells the
  address. Where they do not match it, a deny entry blocks nothing and an
  allow entry lets nothing through.
- **The text of failed Claude Agent SDK runs, with capture off.** The
  sensor of v0.9.0 to v0.11.0 sent the result text of a failed run, up to
  1,000 characters, with `capture_prompts` off too, and the server stored
  it in the run's `session_end` event. Updating the sensor stops it;
  updating the server alone does not. To remove the text already stored,
  first update the sensors. On SQLite, stop Flightdeck and run this with
  `sqlite3` on `flightdeck.db` in the data dir, then `VACUUM;`, which
  clears the old text from the file:

  ```sql
  UPDATE events SET payload = json_remove(payload, '$.error.message')
   WHERE event_type = 'session_end'
     AND json_type(payload, '$.error.message') IS NOT NULL
     AND session_id IN (SELECT session_id FROM sessions
                         WHERE client_type = 'claude_agent_sdk'
                           AND capture_prompts IS NOT TRUE);
  ```

  On Postgres, run this with `psql`:

  ```sql
  UPDATE events SET payload = payload #- '{error,message}'
   WHERE event_type = 'session_end'
     AND payload #> '{error,message}' IS NOT NULL
     AND session_id IN (SELECT session_id FROM sessions
                         WHERE client_type = 'claude_agent_sdk'
                           AND capture_prompts IS NOT TRUE);
  ```

  Runs with capture on keep their text. A run that was resumed counts by
  the setting it first started with: begun with capture on, it keeps the
  text of a later part with capture off, and begun with it off, it also
  loses that of a later part with capture on. A backup taken before still
  holds all of the text, the copy the first start makes included.
- **The text of failed MCP requests, with capture off.** The sensor of
  v0.11.0 and earlier sent the error message of a failed request to an MCP
  server, and the error data the server returned, with `capture_prompts`
  off too. Flightdeck stored both with the event, where they stay.
  Updating the sensor stops it; updating the server alone does not.
- **Tool input of Claude Code sessions, with capture off.** With
  `FLIGHTDECK_CAPTURE_PROMPTS=false` the plugin of v0.11.0 and earlier
  still sent what tools were called with. The server kept the input of
  tool calls out of its database, but stored that of permission prompts
  and refusals (from v0.8.0 on), and those events keep it. Every event
  also passes through the file of the server's message bus, where it
  stays for up to 72 hours by default. Updating the plugin stops the
  sending; updating the server alone stops only the storing of the input
  of permission prompts and refusals.
- **Secrets in the addresses of MCP servers.** The sensor and the plugin
  of v0.11.0 and earlier sent the values of environment variables that a
  server's address refers to, and a URL's password and query as typed. On
  a server that ran with them, look in events about MCP servers, such as
  `mcp_server_attached`, `mcp_server_name_changed`,
  `mcp_policy_user_remembered`, `policy_mcp_warn` and `policy_mcp_block`,
  and in a run's list of MCP servers: what is stored there stays. Updating
  the sensor and the plugin stops the sending; updating the server alone
  does not.
  An MCP policy entry saved with a credential keeps it until you type the
  entry again without it, which you do once your agents are updated.
  Change every credential that was in such an address.
- **Changes that can need an edit in your code or setup,** each explained
  under Changed:
  - A policy block or a stop on Anthropic's `messages.stream()` is raised
    by the `with`: a handler around `stream()` alone no longer catches it.
  - `close()` and `with` work on a litellm stream only where the installed
    litellm has them.
  - A litellm custom provider that sends its request through a patched SDK
    is reported twice, and both calls count toward a token budget.
  - The sensor's `mcp` extra needs mcp 1.30 or later; a CrewAI installed
    beside it must be 1.15.29 or later.
  - A custom directive sent to a flavor no longer goes to its sub-agents.
  - `context_facets` on `GET /v1/fleet` holds nine keys only; `frameworks`
    and the keys that differ for every run are among those gone.
  - With a NATS cluster of your own over TLS, name more than one of its
    servers in `--nats-url`.

**Known limits**

- The Prompts tab has no view of its own for a call of Gemini's
  Interactions API: it draws one as a `generateContent` call, so the steps
  show as JSON.
- When a streamed litellm call carries no cost, its estimated cost is at
  list price, not at a price you gave litellm yourself.

### Security

- **A secret in an MCP server's address stays on the machine.** An address
  can refer to an environment variable (`npx srv --key ${API_KEY}`), or
  hold a password or a token (`https://user:pass@host/mcp?key=...`). Until
  now the variable's value was in the sensor's `mcp_server_attached` and
  `mcp_server_name_changed` and in the Claude Code plugin's
  `mcp_policy_user_remembered` event and its file of remembered approvals,
  and a URL's password and query were in `policy_mcp_warn`,
  `policy_mcp_block`, the run's list of MCP servers and the sensor's error
  message. All of them now show the reference as it is written and a URL
  without its user name, password, query and fragment. A token that an agent's own code puts into a URL's path or a command's
  arguments cannot be told from the rest and is still shown: hand it over
  in a header or an environment variable. Events already stored keep what
  they have. An approval in the plugin's file that holds a value is
  rewritten when its server is next called, unless the variable has another
  value by then: you are asked again, and the old record stays. To drop such
  records, delete `~/.claude/flightdeck/remembered_mcp_decisions-*.json`;
  you are then asked once more about each server.
- **An MCP policy entry that version 0.11 saved may hold a credential.** It
  kept the user name, password and query of a `wss://` URL and of an address
  that starts with a `${VAR}`, and replaced a `${VAR}` in a command with the
  value it had where the server ran. The API and the dashboard show that to
  every holder of an access token until the entry is typed again; a new
  entry is saved without it. Once your sensors and plugins are updated, type
  such an entry again without the credential: the dashboard's dialog opens
  with the stored text, and saving that unchanged keeps the credential. Then
  change the credential.
- **With capture off, the sensor no longer sends the text of a failed MCP
  request.** The exception's message and the error data of the MCP server
  can quote what the tool returned, and went into the event whatever the
  capture setting. The message now reads `<redacted>` and the data is left
  out; the error's type, class and code are sent as before.
- **The sensor's warning that a run may be counted twice shows the
  OpenTelemetry exporter's endpoint without its user name, password and
  query.** It printed the whole URL to the application's log, for the
  OpenAI Agents SDK and Google ADK.
- **With capture off, the Claude Code plugin sends no tool input.** With
  `FLIGHTDECK_CAPTURE_PROMPTS=false` the plugin of v0.11.0 and earlier
  still sent what tools were called with: the command, file path or
  search text of a tool call or a permission prompt, and the whole
  arguments of an MCP call. The server kept the input of tool calls out
  of its database (for permission prompts, see the next entry), but
  every event passes through the file of the server's message bus, where
  it stays for up to 72 hours by default. Now the input does not leave
  the machine, and the events keep the tool's name, time and outcome.
  Updating the plugin stops it; updating the server alone does not.
  `FLIGHTDECK_CAPTURE_TOOL_INPUTS=false`, with prompts captured, now
  also strips the arguments from the model's tool calls in a
  `post_call`, which until now held them whole, the body of a written
  file included: each keeps its type, id and name. With both settings
  on, what is sent does not change.
- **A run with capture off stores no tool input from permission
  prompts.** With `FLIGHTDECK_CAPTURE_PROMPTS=false` the Claude Code
  plugin still sent the command, file path or search text of a tool call
  that asked for permission or was refused, and Flightdeck stored it with
  the signal. The workers now drop it, as they already did for tool
  calls: capture off wins over `FLIGHTDECK_CAPTURE_TOOL_INPUTS`. Signals
  stored before the upgrade keep what they hold.
- **A failed Claude Agent SDK run with `capture_prompts` off stores no
  text.** The sensor sent the failed run's result, Claude Code's own
  message about the failure, as `error.message` of its `session_end`
  whatever the setting, up to 1,000 characters. With capture off the event
  now says what failed and quotes nothing: `error.type`, such as
  `max_turns`, and `error.http_status` when an API call failed with one.
  With capture on, the message about a failed model call is in the run's
  `llm_error`; for a call that failed without an HTTP status, such as a
  refusal, it is there only. Runs stored before the upgrade keep the text
  they hold.
- **Go 1.27.5 and `golang.org/x/net` v0.64.0.** The `flightdeck` binary,
  its image, the split test stack and CI build with Go 1.27.5, which
  fixes six vulnerabilities in the standard library (GO-2026-7037,
  GO-2026-7038, GO-2026-7039, GO-2026-7049, GO-2026-7051 and
  GO-2026-7052); `golang.org/x/net` v0.64.0 carries the same fix for the
  last two.
- **Dashboard dependencies with high or critical advisories are on their
  fixed releases:** es-toolkit 1.53.1, which the charts use, and, in the
  build and test tooling only, vite 8.3.8, cross-spawn 7.1.2 and parse5
  8.1.1. The vulnerability scan no longer excuses picomatch's
  GHSA-fc5q-39xc-vjpf, which GitHub has withdrawn.
- **The Helm chart runs `postgres:16.16-alpine` and
  `nats:2.14.10-alpine`,** up from 16.15 and 2.14.3, for their security
  fixes.

### Added

- `flightdeck connect claude-code --enforce` turns on stops and token
  budgets, the plugin's **Enforcement** option, and `--no-enforce` turns
  them off, with no trip through `/plugin`. `--no-capture` and
  `--billing-mode` are refused for Claude Code, whose plugin has no option
  for them; the message names the variable to set instead.
- `flightdeck --otlp-content off` (`FLIGHTDECK_OTLP_CONTENT=off`, and
  `flightdeck.otlpContent` in the Helm chart) stores no content that
  arrives over OpenTelemetry: no prompts, responses, tool input or
  output, or error text. It wins over an exporter's
  `flightdeck.capture_prompts=true`, on the resource or in the
  `X-Flightdeck-Attributes` header, and the exporter is told in its
  export response. Content still waiting to be stored when the server
  restarts with it is dropped too; content already stored stays. The
  default, `declared`, is the behaviour until now. `flightdeck service
  install` takes the flag and must be given it again each time.
- `GET /v1/agents/summaries?agent_id=<id>,<id>` returns the activity
  summary of up to 100 agents in one answer, in the order asked for, with
  the `period` and `bucket` of `GET /v1/agents/{agent_id}/summary` and the
  same numbers.
- `GET /v1/sessions/{id}/turns` returns a run arranged into turns, newest
  first: each prompt with its model calls, tools, sub-agents, errors,
  policy events and signals, their latency, tokens and cost, and no
  captured text. An event may carry a `turn_id` (1 to 128 printable ASCII
  characters, no spaces), an id and never the prompt's text, that names
  its turn; the Claude Code plugin sends Claude Code's own id of the
  prompt. In runs stored without one, turns are inferred from the prompts.
- An OpenTelemetry exporter that can set request headers but no resource
  attributes can declare them in `X-Flightdeck-Attributes`:
  `flightdeck.capture_prompts`, `flightdeck.flavor`,
  `flightdeck.billing_mode`, `flightdeck.user` and `host.name`, in the
  syntax of `OTEL_RESOURCE_ATTRIBUTES`. The header wins over the resource,
  except that `flightdeck.capture_prompts=false` on either side keeps
  content out. `flightdeck.user`, new as a resource attribute too, names
  the user of the agent instead of the one the telemetry carries.
- `POST /v1/heartbeat` takes `include_sub_agents`: the answer is then the
  oldest directive pending for the session or for one of its sub-agents
  that is still open, and its `session_id` names the one it is for. With
  it, a client that cannot tell which of its sub-agents is running can
  stop the run when one of them reaches its token budget.
- The OpenTelemetry receiver accepts an uncompressed request body of up
  to 16 MiB instead of 4, for exporters that can neither compress nor
  split an export. A gzip body stays at 4 MiB as sent and 16 MiB
  inflated. A proxy of your own in front of Flightdeck must let 16 MiB
  through on `/ingest/`; the Helm chart's `values.prod.yaml` and the
  split compose file do.
- `flightdeck backup` copies the SQLite database while Flightdeck runs,
  with nothing else installed (no `sqlite3`, on Windows too), to
  `~/.flightdeck/backups/` or the file you name, checks the copy and
  never writes over an existing file. `flightdeck restore <file>` puts a
  backup back: it refuses while Flightdeck runs, checks the backup
  first, keeps the database it replaces as
  `flightdeck.db.replaced-<time>` with its write-ahead log, and puts it
  back if anything fails, so a restore never leaves you without a
  database. Both work in the Docker image (`docker exec … flightdeck
  backup`); on Postgres they print the `pg_dump` or `psql` command.
- A start that upgrades a SQLite database's schema first copies it to
  `backups/before-<version>-<time>.db` and keeps the last two such
  copies, the way back to the release before; with too little free disk
  for the copy it says so and starts all the same.
- `flightdeck service install` keeps Flightdeck running on Linux and
  macOS: it starts it now and at every login, and again within seconds
  if it dies, so a reboot or a closed terminal no longer loses Claude
  Code sessions. It needs no sudo: it writes a systemd user unit
  (`~/.config/systemd/user/flightdeck.service`, its log in the journal)
  or a launchd agent (`~/Library/LaunchAgents/com.flightdeck-hq.flightdeck.plist`,
  its log in the data dir) that runs this `flightdeck` with the flags
  given to `install` (`--port`, `--public`, `--data-dir`, …), waits for
  it to answer and prints the dashboard's address. The wait is 90
  seconds, longer for a large database, whose first start after an
  upgrade copies it, and 300 seconds on Postgres. The log on macOS stays
  small: above 10 MiB the server moves it to `flightdeck.log.1`, over
  the one before. Running it again
  applies new flags or a new binary; `flightdeck service status` shows
  whether it runs and answers, `restart` restarts it, and `remove`
  removes it and leaves the data. A `flightdeck` started while the
  service runs says so. On a Homebrew install it points to `brew
  services` unless given `--no-brew`; on a server nobody stays logged in
  to, it prints the `loginctl enable-linger` command that keeps it
  running from boot. Not on Windows, where Flightdeck runs in its window
  (guides/windows.md).
- The install command on Linux and macOS (`install.sh`) offers it once
  the binary is installed: `Start Flightdeck now and at every login?
  [Y/n]`, asked only on a terminal and printed as the command to run
  otherwise, as the offer to connect coding agents is;
  `FLIGHTDECK_SERVICE=yes` or `no` answers without asking, and the
  service gets the `FLIGHTDECK_` variables set for the install
  (`FLIGHTDECK_PORT`, …). Nothing is asked as root or where the system
  cannot run the service. Run again to install a new release, the
  installer stops that service before it replaces the binary and starts
  it after, so the new release is the one that runs, with the service's
  flags as they were.
- `--database-url-file` (`FLIGHTDECK_DATABASE_URL_FILE`) reads the
  database URL from a file at every start, so a Postgres password stays
  off the command line; the service takes its database this way.
- The run rows of `GET /v1/fleet` (`recent_sessions`) and
  `GET /v1/sessions` carry `attachments`, the times the run was
  re-attached, oldest first: always an array, the newest 100.
  `attachment_count` still counts all of them, and
  `GET /v1/sessions/{id}` still returns all of them.
- The same run rows carry `end_reason`, the reason the run's newest end
  gives: Claude Code's own (`clear`, `logout`, …), or `interrupted` for a
  sub-agent that was cut off. It is absent when the run has no end or that
  end names no reason.
- The agent drawer's **Open in swimlane** reads `Open in swimlane ·
  3 runs`, in the accent of the Fleet row's runs chip, when the agent
  has two or more runs at once in the window the swimlane opens on, so
  an agent the swimlane splits into lanes stands out. The count is the
  runs chip's and follows runs as they start and end; with one run the
  button is unchanged.
- The sensor meters and enforces Gemini calls made through the
  google-genai SDK (1.64 and later), on the Gemini API and on Vertex AI:
  `client.models` and `client.aio.models` (`generate_content`,
  `generate_content_stream`, `embed_content`), chats, and every framework
  that calls Gemini through it, including Google ADK's default model,
  LangChain's `ChatGoogleGenerativeAI` and CrewAI's Gemini provider.
  `patch()` covers it as `Provider.GOOGLE_GENAI`. Each request Google
  bills is one call, so each round of automatic function calling is its
  own `post_call`, with a `tool_call` for each function the model asked
  for, and a policy block or a stop applies at the next round. Calls
  report `provider=google`, the `gemini-api` or `vertex` platform, the
  model that answered, thinking tokens as reasoning (counted in the
  output), cached tokens and the service tier, and a 429 per-day quota,
  a rate limit, a rejected key, an overloaded model or a safety stop as
  their own errors. With capture on, the content is what the provider
  received and returned: the request body the SDK built (its
  `contents`, `systemInstruction` and `tools`, in the body's own
  spelling) and the response body. `playground/43_google_genai.py`
  exercises it against the real API.
- **Gemini's Interactions API is metered, held to policies and captured
  too:** `client.interactions.create`, sync, async and streamed, on
  google-genai 2.9 and later, also when Google ADK makes the call
  (`use_interactions_api`). Each request Google bills is one call, a call
  of a tool Google hosts (Google Search, code execution, …) is a
  `tool_call`, and with capture on the request and the answer are stored
  as they were sent and received. A `background=True` run is counted when
  your code reads its finished result, or on the sensor's estimate when
  the session ends first. A known limit: the Prompts tab has no view of
  its own for these calls. It draws them as `generateContent` calls, so
  their steps show as JSON.
- The Prompts tab shows a Gemini call in its own terms: its system
  instruction, its contents turn by turn with their `user` / `model`
  roles, its tools by name (each function declaration with its
  parameters, each built-in tool such as `googleSearch` or
  `codeExecution`) and its response's candidates. A function call shows
  its name and `args`, a function response is labelled with the
  function it answers, a thought is marked apart from the answer, inline
  data is a placeholder with its type and size (never the bytes; a
  payload cut to fit the event size limit says so, with its full size),
  and code execution shows its code and result; a turn's thought
  signatures are one mark, their values in the JSON view. A prompt the safety
  filters blocked says so, and the response shows the token line every
  provider's does.
- The Prompts tab shows an OpenAI Responses call's response in the
  Responses API's terms instead of as the whole response object: its
  output items in order, a message's text, a `function_call` as the
  same call shows when it is passed back in the next request's input
  (its name, `call_id` and arguments), a `reasoning` item's summary with
  a mark when it carries encrypted content (never shown, in a response
  or when the item is passed back in a request, which showed it as
  JSON), a hosted tool's call (`web_search_call`, `file_search_call`,
  `code_interpreter_call`, `computer_call`, `image_generation_call`, the
  MCP items, a custom tool's call) labelled by its type with the fields
  that say what it did (a code interpreter's image output as `data URL`
  rather than its bytes), an image generation's result as a placeholder
  with its size (saying so when the sensor cut it to fit the event size
  limit), and any other item as its JSON. A response that did not
  complete shows its `status` and reason, a failed one its `error`, and
  the token line reads the Responses `usage`. This holds for the
  sensor's Responses calls and litellm's, streamed ones included (the
  stored response is the final one the stream carried).
- The Prompts tab shows a model's refusal labelled `refusal`, apart from
  its answer text: an OpenAI chat message's `refusal` field, in a
  response (which showed the whole response object) and passed back in
  a later request (which showed `(empty)`), as a Responses `refusal`
  part already showed in a request, and that part in a response.
- The Prompts tab shows an embeddings call's input, which it left out
  (it showed only an empty response, `{}`): under Input for an OpenAI or
  litellm call, under Contents for a Gemini `embed_content` call, drawn
  as the expanded event row draws it (text, token ids with their count,
  a list of inputs behind its count, any other value as its JSON), with
  the stored input byte for byte in the JSON view. Its Output section
  shows the call's vector count and dimension (the event's metadata;
  no response body is stored for an embeddings call) rather than an
  empty response. The run drawer's Prompts list now lists embeddings
  calls beside the run's other calls, each with its `EMBED` badge, time
  and model and opening this view, so a run whose only content is
  embeddings lists its calls, and its "View Prompts →" and "← Back to
  event list" no longer land on "No content was recorded for this run."
- In the per-agent swimlane modal, the run lanes and the Live feed are
  linked: hovering a lane lights its run's rows in the feed, hovering a
  feed row lights its run's lane and the event's circle, and clicking a
  lane's label filters the feed to that run, with a `Run <id8> ×` chip
  (or `Esc`) to clear it; the filter holds while its run is quiet, and
  the feed says so. With **Show sub-agents** on, each sub-agent gets its
  own group of run lanes under the parent's. When lanes are out of view,
  a `2 more below` cue (and `1 more above` once scrolled) counts them
  and scrolls to the next one, from space of its own that no lane
  content passes under.
- The per-agent modal fetches a run's whole history when the Fleet page
  has cached only its newest events, so the modal's wider ranges show
  the run's older events and start; it fetches at most four runs at
  once and cancels them when it closes.
- The per-agent swimlane modal draws one lane per run. An agent with
  several runs at once, such as a Claude Code sub-agent role the
  coordinator fans out, gets a lane for each run, sized to fill the
  modal down to the Live feed (between 40 and 144 px), labelled with
  the run's short id, state, model and tokens so far. When the lanes do
  not fit, the Live feed gives up height first, down to its header and
  three rows, until three lanes show whole; past that the lanes scroll
  (not once you have dragged the feed's height yourself). The lanes
  draw larger event circles, and where there is room a tool call shows
  its tool name and an LLM call on another model than the run's shows
  that model, beside the circle or, on a tall lane, above and below
  it; text never shows under the label column or past "now". A run
  that finishes keeps its lane until it leaves the selected window,
  and lanes are ordered by the start of each run's first segment in
  the window, so a new or resumed run opens a lane at the bottom and
  the lanes shown do not jump while you watch; the lanes below a run
  move up only when it leaves the window, and a resumed run's lane
  moves once, when its earlier segment leaves the window. A lane names
  the model most of the run's calls in the window used and keeps it
  until another model leads by two calls, so its label holds while the
  run switches models back and forth.
- A Fleet row whose agent has two or more runs at once (a row split
  into run lanes) shows a chip under its status badge (`3 runs`,
  `9+ runs` past nine) that opens the per-agent swimlane modal for
  that agent.
- **Google ADK sub-agents as child sessions.** `patch()`
  (`Provider.GOOGLE_ADK`) adds a plugin to every Google ADK runner: each
  sub-agent run lands as a child session of the sensor's session (an
  agent reached by `transfer_to_agent`, each sub-agent a
  `SequentialAgent`, `ParallelAgent` or `LoopAgent` runs, an
  `AgentTool`'s agent nested under the agent that called it), with an
  `agent_handoff` signal for each transfer. The root agent is the
  sensor's session, and the model calls stay on it, metered on ADK's
  default `Gemini` model (through the google-genai patch, in its
  interactions mode too), on `LiteLlm` and on ADK's Anthropic models.
  Call `patch()` before building runners and before the first `LiteLlm`
  call. When your application stops reading a `run_live` stream, the
  agents still open, an `AgentTool`'s among them, end normally; when its
  own task was cancelled, they end in error. Read the stream under
  `contextlib.aclosing` to have that for every cancellation: after a plain
  `async for`, one that `asyncio.timeout` made while the application was
  handling an event can no longer be seen when the stream closes, and the
  agents end normally. When ADK's OpenTelemetry spans also go to the
  sensor's own Flightdeck server, the run would be counted twice, and the
  first run logs one warning that names
  [#279](https://github.com/flightdeckhq/flightdeck/issues/279).
- `flightdeck connect claude-code` says so when the shell finds no
  Node.js, or one older than 22, which the plugin's hooks run on: a line
  with the plan and after the closing line. It connects all the same.

- **Claude Agent SDK runs show what each tool did.** A tool call in a run
  observed by `flightdeck_sensor.patch()` now carries its result (with
  `capture_prompts` on), whether it failed, and how long it took, and it
  counts in the error facets when it failed. A call that was refused is
  not an error: it adds a "permission denied" line to the run's feed.
  Calls to an MCP server appear as MCP tool calls under the server's
  name, so the MCP filters find them; before, they were plain tool calls
  named `mcp__server__tool`. The run's context says how it was started
  (`entrypoint`, `sdk-py` by default). To read results the sensor raises
  the SDK's `max_buffer_size` when you did not set it; with your own
  value, or a custom transport, tool times are left out.
- **Claude Agent SDK runs show how long their calls took and how each
  turn ended.** Each model call the SDK shows has a latency, so SDK runs
  count in the latency charts. Every turn adds a `turn_ended` signal to
  the run: its outcome (`interrupted` when someone stopped it), its
  duration, its model turns and refused calls and, on a run billed per
  token, the cost Claude Code states for it (`cost_reported`), kept for
  comparison and never added to Flightdeck's estimate. A turn that ended
  on a failed model call now has an `llm_error`, so it counts in the
  error views; before, only the run's state showed it. A compacted
  conversation adds a `context_compacted` signal.
- **The dashboard says what a Claude Agent SDK run's turns and calls
  mean.** A turn's line in a run's Timeline and in the Live feed reads
  `turn ended · 12.4s · 3 model turns · $0.012 reported`, and starts with
  how the turn went when it did not go well: `turn ended · failed`,
  `turn ended · error_max_turns`, `turn interrupted`. A model call whose
  output count is not Claude Code's own ends with `output estimated`, and
  the event that stands for the calls the SDK did not show with `calls not
  in the stream`. The Prompts tab of a compaction in such a run says that
  the event carries no captured text, not that capture is off: the SDK
  never gives the summary. A Timeline or Live feed line too long for its
  row now ends in an ellipsis and keeps its provider logo.

### Changed

- **A policy block or a stop on Anthropic's `messages.stream()` is raised
  by the `with`, not by `stream()`.** `BudgetExceededError` and
  `DirectiveError` come when the manager is entered, where the request
  goes out. Code that catches them around `stream()` alone must move the
  handler to the `with` or `async with`.
- **`close()` and `with` work on a litellm stream only where litellm has
  them** (1.113 does, 1.106 does not). The stream the sensor hands back
  has what the installed litellm's own has; the sensor of v0.11.0 added
  both. On an older litellm use `aclose()` on an async chat stream, or
  read the stream to its end.
- **A litellm custom provider that sends its request through a patched SDK
  is reported twice,** as the litellm call and as the SDK call, and both
  count toward a token budget. "An SDK call a litellm callback makes" under
  Fixed says why.
- The Docker image's health check gives a start 300 seconds before a
  failed check counts, up from 60: the first start after an upgrade
  copies a SQLite database before it migrates it, which a large one on a
  slow disk does not finish in a minute.
- `flightdeck connect` with no agent named lists the agents that are not
  on this machine on one last line, `Not found here: …`, instead of a
  block each. An agent that is there is listed as before.
- **Claude Code sessions show interrupted turns and who stopped them,
  shell commands run by skills, and directories added.** An interrupt is
  a `turn_ended` signal with `outcome=interrupted`; the cut-off call is
  sent with it instead of at the next hook, and a tool call that was
  stopped while it ran, which was not recorded before, is a failed tool
  call marked interrupted. A shell command embedded in a skill or command
  file is a `skill_command_requested` signal, its text stored only while
  tool inputs and prompts are both captured, and a directory that joins the ones Claude may work
  in is a `directory_added` signal. Interrupts need Claude Code 2.1.335
  or later, the tool call an interrupt stopped 2.1.339, skill commands
  2.1.332. In the dashboard they are lines of the run's Timeline, of the
  Live feed and of the Events page, such as `turn interrupted · by user`,
  `skill command · /pr-summary · Bash` and `directory added ·
  /work/other-repo`.
- **Claude Code over OpenTelemetry says more about each call.** A reply
  that was interrupted or whose stream broke is marked `ABORTED` instead
  of completed, with its tokens and cost (Claude Code reports these since
  2.1.349); a call has its speed and its reasoning effort; an API error
  Claude Code gave up on in the conversation is `terminal`; and the
  requests it makes to check a key, a quota or a model when it starts are
  not counted as calls. Totals can step up when you update Claude Code to
  2.1.349 or later: it then also reports stopped and retried replies and
  background requests, which were billed before and never reported. Such a
  background request, often on a smaller model, is not taken for the
  session's model, and neither is the plugin's compaction call.
- **The addresses in an MCP policy are read by one written algorithm**,
  not by each language's URL parser, so spellings of one address are one
  server: escaped characters, `..` segments, a trailing dot on the host,
  IPv6 forms, `ws://` and `wss://`. The API keeps `${VAR}` references in
  an entry as typed instead of expanding them from its own environment,
  and drops the query and user-info beside them, also when the whole start
  of the address is a reference (`${MCP_BASE}/mcp?key=...`). A reference's
  default is kept as typed, so it must not hold a credential. The API
  refuses with 400, naming the entry, a URL that common parsers read
  differently (write it as `https://host/path`, an IPv6 address in
  brackets and an international host in its `xn--` form) and an entry that
  repeats another's server and name, which was a 500;
  `/v1/mcp-policies/resolve` gives such a URL the strictest decision the
  policy holds. An entry can name a server that has no address, as
  `named://unidentified/<name>`. **Entries you have keep applying** to the
  servers they name, in this version's server, sensor and Claude Code
  plugin, and stay as they are stored until you type them again, also when
  another entry of their policy changes. **Update the sensor and the
  plugin together with the server, and before you add an entry, or type
  one again, for a `ws://` or `wss://` server, for an IPv6 address, with a
  `${VAR}` or in another spelling than the agent's:** sensors and plugins
  of version 0.11 do not match these in this version's form, so a deny
  entry would block nothing there. Typed again, an entry is refused in a
  spelling that version 0.11 took: an IPv6 address without its brackets
  (`https://::1:8080/mcp`), a host in Unicode, `127.1`, an IPv6 zone, a
  port over 65535, a backslash.
  `guides/mcp-protection-policy.md` says how to write an address.
- **The sensor and the Claude Code plugin read addresses by the same
  algorithm.** An entry with a `${VAR}` reference applies on each host to
  the server the reference stands for there, and an entry for a `ws://` or
  `wss://` server applies. A server whose URL cannot be read for certain
  gets the strictest decision the policy holds: an allow entry no longer
  lets it through and any deny entry for a URL applies to it. In allowlist
  mode the plugin asks about it at every call, also when it was approved
  before, and says how to write the URL. A server whose own URL has a host
  in Unicode, `127.1`, a zone, a port over 65535 or a backslash is one of
  these: an allow entry for it applies once the agent's configuration has
  the URL in a form that can be read, an international host in its `xn--`
  form. So is a URL in which a variable in the user name or password leads
  to another host than the one shown
  (`https://evil.example${VAR}@allowed.example/mcp`, the value starting
  with a slash), whatever other variables it has. With no entries in
  blocklist mode, the default, nothing changes. Every other approval given
  before the upgrade still counts for the server it was given for.
- **`context_facets` on `GET /v1/fleet` holds nine keys, 50 values each:**
  `os`, `arch`, `hostname`, `user`, `git_branch`, `git_repo`,
  `orchestration`, `python_version` and `process_name`, the most common
  values first. The keys that differ for every run (`pid`, `git_commit`,
  `claude_code_session_id`) made the answer grow with every run ever
  recorded; they, `frameworks` and every other context key are gone from
  it. The dashboard showed none of them there, `GET /v1/sessions` still
  returns each run's whole `context`, and Analytics counts sessions by
  framework.
- The Fleet page and the Events page's filter counts load faster on a
  long history: the counts of a filtered window come from one read of its
  events instead of twenty.
- Analytics charts over a long window load faster, with the same numbers.
  An estimated-cost chart finds the price of a model once instead of once
  per call: over 90 days of a history of 1,000,000 events it took 3.1 s
  on SQLite and 2.6 s on Postgres and now takes 1.4 s and 0.8 s. The
  other daily charts take about a third less on SQLite.
- **A custom directive sent to a flavor no longer goes to its
  sub-agents.** `POST /v1/directives` with `action=custom` and `flavor`
  (a send to the whole flavor from the Directives page) reaches the
  flavor's live sessions that are not sub-agents, which run in their
  parent's process, and answers 404 when there are none. A custom
  directive reaches the run it is sent to, so send one meant for a
  sub-agent to its parent run. The Directives page says so where it
  offers the target, and names how many runs a send reached. Stopping a
  flavor still stops its sub-agents.
- **The response to an event says which session a directive is for**, in
  `directive.session_id`, and an event may ask for the directives of up to
  16 other sessions in `directive_session_ids`, so a client that runs
  sub-agents can receive a Stop on the run while only they make calls.
  `features` on every response lists `child_directives` when the server
  does this. Sensors and plugins up to 0.11 work as before. A
  `parent_session_id` equal to the event's own `session_id`, which the
  Claude Code plugin sent on the call of a tool named `Task`, is now stored
  as no parent, and the plugin no longer sends it.
- **The sensor's `mcp` extra needs mcp 1.30 or later** (`mcp>=1.30,<3`,
  was 1.28): mcp 1.28 carries five published advisories fixed in 1.30.0.
  The floor sat at 1.28 because CrewAI pinned `mcp~=1.28.1`; CrewAI
  requires `mcp>=1.30,<2` since 1.15.29, so the extra needs that CrewAI or
  a later one beside it. mcp 1.x and 2.x are both still supported.
- **The sensor supports Python 3.15.** Releases 0.5 to 0.11 do not
  admit it, so on 3.15 `pip install flightdeck-sensor` passed them over
  and installed 0.3.1, the newest release with no upper limit: if
  `pip show flightdeck-sensor` names that version, upgrade. CI runs
  the sensor's tests on 3.15 with the agent frameworks, with the newest
  provider SDKs and with Google ADK. CrewAI (Python 3.13 at most) and
  litellm before 1.109 do not support 3.15.
- The sensor is tested against current SDK releases, google-genai 3
  among them: anthropic 2.25, openai 2.54 and 3.66, google-genai 3.9 (the
  floor stays 1.64), litellm 1.113, mcp 1.30 and 2.3, CrewAI 1.15.51,
  LangGraph 1.3, OpenAI Agents 0.27 and Google ADK 2.16. LlamaIndex's
  Anthropic LLM works again on current anthropic releases from
  llama-index-llms-anthropic 0.13.1 for the Claude 5 generation and Opus
  4.7 and 4.8; for older models it still sends the `temperature` the SDK
  rejects.
- The dashboard stays fast on a large SQLite database. SQLite now keeps
  statistics for its query planner, and without them a page read the
  wrong index: on a year of 1,000,000 events the Fleet took 30 s (the
  API's timeout) and now takes 0.7 s, the run listing (`/v1/sessions`)
  3.6 s and now a few milliseconds, and a deep page of it went from the
  30 s timeout to 73 ms. The statistics are gathered when Flightdeck
  starts, after its migrations: a moment when they are current, and
  the first time on an existing database about 0.15 s per million
  events when the file is in memory, longer when it is read from disk
  (13.7 s for a cold file of 1,000,000 events, which the start-up block
  then reports in a `Statistics` line). While Flightdeck runs they are
  refreshed hourly, in steps that never hold up writes for more than
  750 ms. The Events page's sidebar counts over 7 days went from 3.3 s
  to 0.1 s on SQLite, and the Fleet's recent runs no longer compute
  their columns for every run of an agent.
- A release started on a database that a newer release has migrated
  now says so, with the two schema versions and what to do (install
  the newer release, or restore the copy taken before the upgrade),
  instead of golang-migrate's `no migration found for version N`.
- **Going back to v0.11.0 or older after this upgrade takes a restore.**
  The first start of this release migrates the database, and v0.11.0 does
  not start on it after that: it stops with golang-migrate's `no
  migration found for version …`, and it has no `flightdeck restore`. On
  SQLite, stop Flightdeck and run `flightdeck restore` on the copy in
  `backups/before-<release>-<time>.db` with this release, then install
  v0.11.0; or, with v0.11.0 already installed, stop Flightdeck (a service
  with `systemctl` or `launchctl`: v0.11.0 has no `flightdeck service`)
  and replace `flightdeck.db` with that copy by hand, with no
  `flightdeck.db-wal` or `flightdeck.db-shm` of the newer database left
  beside it. On Postgres, load a dump taken before the upgrade.
  `guides/self-hosting.md` has the steps.
- The first start moves the database schema from version 37 to 40: a
  column for system prompts that are lists of blocks (000038, see "A call
  whose system prompt is a list of content blocks" under Fixed), and a
  column of `events` that says whether an event stored from now on holds
  captured content, with an index, and a one-row table, `retention_state`
  (000039 and 000040). Nothing reads the last three yet, and no stored
  data is changed or removed.
- **With a NATS cluster of your own over TLS, name more than one of its
  servers in `--nats-url`,** separated by commas. Flightdeck no longer
  takes the cluster's other servers from what a server says before the TLS
  handshake, so with one address and a NATS older than 2.12 it has no
  server to turn to when that one is down. The embedded NATS and the Helm
  chart's own are not affected.
- The library behind the dashboard's live feed, `gorilla/websocket`, is on
  a newer upstream commit (`v1.5.4-0.20240701034025-d67f41855da4`). The
  advisory that prompted it, GO-2026-6278, has since been withdrawn from
  Go's vulnerability database, and no Flightdeck code path was exposed to
  it. A request to `/api/v1/stream` that asks for an upgrade
  (`Connection: Upgrade`) without the `Upgrade: websocket` header is now
  answered 426 Upgrade Required, not 400.
- **The Prompts tab's two views are named for what they show:
  Rendered and JSON.** Each box's toggle read "Pretty | Raw", and the
  tab called Raw was the one that showed indented, highlighted JSON. The
  views are unchanged: Rendered (the default) shows the content for
  reading (text, content blocks, tool cards, parts), and JSON shows the
  value exactly as stored. Notes that pointed at the old name now say
  JSON (a Gemini turn's mark reads `thoughtSignature · opaque bytes, in
  JSON`).

### Fixed

- **A directive for one run is no longer sent to every run of the flavor
  when the run's id is missing.** On the Directives page, "Specific run"
  with an empty Run ID sent the directive to every live run of the
  flavor. Send Directive now stays disabled, with the reason beside it,
  until the field holds a whole run id.
- **A Claude Code call with very long content is no longer lost on a busy
  machine.** The plugin cuts captured content that is over the event size
  limit, and did so inside the two seconds a POST has. When the cutting
  alone took that long, every attempt failed as `cannot reach <server>:
  timeout`, and the session's later calls waited behind that one. The two
  seconds now start once the event is ready to send.
- **Every install prices the retired Claude models.** The price
  overrides that ship with Flightdeck, among them six Claude models
  Anthropic has retired, were only in the Docker image, so an instance
  installed with `install.sh`, Homebrew, pip or a downloaded archive
  showed no estimated cost for calls on those models. The binary now
  carries them. A `pricing.yaml` of your own (`FLIGHTDECK_PRICING_PATH`,
  `/etc/flightdeck/pricing.yaml` or `./pricing.yaml`) replaces them, as
  before; one with a mistake is still ignored as a whole, but the
  shipped overrides then apply, and the log names the line. The image no
  longer has a file at `/etc/flightdeck/pricing.yaml`, and in the
  repository the file moved from `pricing.yaml` to
  `api/internal/store/pricing.yaml`: start a file of your own from
  there.
- **A block of an MCP server that reports no name, or has no URL or
  command, reaches the dashboard.** Ingestion refused the sensor's
  `policy_mcp_block` for a server in the agent's own process and for an
  mcp 2.x server that does not identify itself, because the name or the
  address was empty. The first is now `named://unidentified/<name>`, which
  a policy entry can name too, and the second is called `unnamed`; both are
  in the run's list of MCP servers.
- **A blocked or warned `read_resource` is reported.** The sensor blocked
  the call, but its `policy_mcp_block` or `policy_mcp_warn` was never sent:
  the resource's URI was put into the event as an object that JSON cannot
  write.
- Two MCP servers that report one name over the same transport are both in
  the run's list of MCP servers. The sensor listed the first only.
- An MCP policy entry for a URL with an escaped character in its path,
  such as `https://example.com/a%20b/mcp`, was stored decoded and matched
  no agent. It is stored as agents send it, and an entry with a `${VAR}`
  in its host is no longer refused.
- **A reported cost is the same on both databases.** The API returned
  `cost_reported` rounded to eight decimal places on Postgres and with
  every decimal the client sent on SQLite. Flightdeck now rounds it to
  eight places before it stores it, on both. Events already in a SQLite
  database keep the value they have.
- **A Claude Agent SDK run's tokens and cost are complete.** The SDK's
  messages state a call's output only as a placeholder, a handful of
  tokens, and leave some calls out (a sub-agent's final report, a
  compaction, a session title), so runs, their cost and token budgets
  were counted far too low. The sensor now settles each turn against the
  totals the SDK's result states: a run that was not resumed adds up to
  Claude Code's own count per model, one-hour cache writes included,
  except that a model's output can read high, until the model is used
  again, after an estimate that was too high. A call's output is
  estimated from its text until the turn ends, and
  `provider_metadata.output_tokens_source` marks a count that is not
  Claude Code's own; calls the SDK did not show arrive as one model call
  per model, marked `query_source=unlisted`, without content. The first
  turn of a resumed run, or of a run on a custom transport, reports only
  the calls the SDK showed. Runs already stored keep their low output
  counts: there is nothing to correct them from.
- **A Claude Agent SDK client that connects again is reported again.**
  When a `ClaudeSDKClient` disconnected and connected again with
  `resume` or `continue_conversation`, nothing of the second connection
  reached Flightdeck: its calls, tokens and tools were missing, and a
  token budget did not count them. The second connection now re-opens
  the session, adds to it and closes it again. The sensor also takes the
  client's options as they are when it connects, not when it was built:
  a `resume` you set on your own options object in between was ignored.
  A stop for one connection no longer blocks the prompts of the next,
  and a client built before `flightdeck_sensor.init()` or `patch()` is
  reported from its next connection.
- **Claude Agent SDK runs: three corrections.** A `ClaudeSDKClient` run
  with the SDK's `wait_for_background_agents` option is reported; it was
  missing. A model call is dated when it ended, not when the next message
  arrived, which was after its tools had run. The run's MCP servers are
  listed as objects, like every other client's, so the run drawer's MCP
  servers panel shows them and the session list works on SQLite.
- **Claude Desktop's Code tab, and Claude Code under a service name of
  your own, are accepted over OpenTelemetry.** Flightdeck knew Claude Code
  by `service.name=claude-code` and rejected every session with another
  name, which Claude Desktop sends since 2.1.332 and Anthropic's Agent SDK
  guide recommends. It now goes by the instrumentation scope. A name you
  set with `OTEL_SERVICE_NAME` is the flavor unless `flightdeck.flavor` is
  set.
- **The most specific token policy applies.** Once the workers had read
  an organization-wide policy, they applied it for up to five minutes to
  sessions whose flavor, or which themselves, had a policy of their own,
  so an agent could be stopped below its budget or run past it. Each
  session now gets its own policy, then its flavor's, then the
  organization's. A policy created for a running agent takes effect
  within 30 seconds, an edited or deleted one within five minutes.
- **A slow dashboard request has the documented 30 seconds.** The
  `flightdeck` binary cut every request to `/api` after 15 seconds and
  answered 503 with an empty body, which is what the Fleet and Analytics
  pages of a very large database ran into. A request now gets 30
  seconds, and one that takes longer the documented
  `{"error":"request timeout"}`.
- **A Postgres URL with `options=-c%20...` works.** The binary rewrote
  the URL with `+` for each space, which Postgres refused
  (`unrecognized configuration parameter "+work_mem"`), and never
  started. The URL is now used as written, and a `jit` or `lock_timeout`
  set inside `options` is kept.
- **PgBouncer no longer needs `ignore_startup_parameters` for
  Flightdeck.** Its own two settings, `jit` and `lock_timeout`, are set
  once connected instead of being sent at startup, which PgBouncer
  refuses (`unsupported startup parameter: jit`). guides/self-hosting.md
  says what a pooler does need: session mode and a pool of 80 per
  instance.
- **"Try it out" in the Swagger UI calls the server that shows the
  page.** Both specifications named ports of the old separate services
  (`localhost:8081`, `localhost:8080`), and neither said how to send the
  token, which the Authorize button now takes. `GET /v1/stream`
  documents its 400 and 426 answers.
- **A coding agent's first event right after a start no longer waits for
  the price list.** The first start after an install or an upgrade
  writes the built-in prices into the database, and on SQLite every
  event that arrived meanwhile waited for it. The write took about 0.4 s
  on a fast machine and could outlast the Claude Code plugin's two
  seconds on a slow or busy one; it now takes about a tenth of that.
- **The session list no longer fails because of one session's MCP
  servers.** A Claude Agent SDK run that used MCP servers reported them
  by name. On SQLite, once one such run was stored, `GET /v1/sessions`
  answered 500 and the dashboard listed no sessions at all; on Postgres
  the run showed no MCP servers. The names now count, in the list, its
  `mcp_server` filter and the agent drawer, for the runs stored before
  too. No other value a client puts in its context fails the list, or
  keeps a server attached later out of the session.
- **An event the server cannot read is refused, not lost.** A field of
  the wrong JSON type, for example a number in `originating_event_id`, was
  answered 200 and the event was then dropped. `POST /v1/events` and
  `POST /v1/heartbeat` now answer 400 and name the field and the type it
  takes; `POST /v1/events` also refuses `5.0` in an integer field such as
  `latency_ms`. What the released sensor and Claude Code plugin send is
  accepted as before.
- **A request the query API fails is in the log.** The sessions list, the
  events list and its facets, and search answered 500 without a word
  about why.
- **A compaction's tokens count in a Claude Code session.** The model call
  that writes a compaction's summary is in no transcript, so the plugin
  missed it: about 20,000 tokens for a short session, more for a long
  one. It is now a `post_call` on the session, or on the sub-agent that
  was compacted, with its model, tokens and cache split, and
  `provider_metadata.query_source` set to `compact`. It needs a Claude
  Code that keeps a record of these calls (seen in 2.1.339 and later);
  without one they stay uncounted. An interrupted compaction is still not
  counted: Claude Code records no usage for it.
- **The Claude Code plugin leaves no stray folder on Windows.** The first
  MCP server a user approved made a folder in `~/.claude/flightdeck` named
  like the approvals file without its last letter. One that is there
  already is empty and can be deleted.
- A run no longer shows "Shutdown in progress" because a stop is still
  pending for another run of the same flavor: `has_pending_directive` on
  `GET /v1/sessions/{id}` now counts only stops that will reach that
  session.
- **Current models have prices again.** The built-in price list dated
  from 2026-10-25, so metered calls on claude-opus-5-6,
  claude-sonnet-5-6, claude-fable-5-2, gpt-6.1-terra, gpt-6.2-sol,
  gpt-6.3-astra and the other models released since showed no estimated
  cost, and a token policy could not degrade to them. The list is
  refreshed to 2026-12-25, price changes and retirement dates included;
  the cost of past sessions follows it, because cost is computed when it
  is read. Fast mode on claude-opus-5-6 through Claude Models on Google
  Cloud (Anthropic managed) is priced at twice the standard rate. A
  model whose retirement date has passed, such as gpt-5, gpt-5-mini or
  gemini-2.5-flash, is no longer accepted as a new `degrade_to`. A
  refresh now keeps the models litellm has stopped listing, so sessions
  recorded on a retired model keep their cost, and the fast-mode premium
  of a model that no longer offers fast mode, such as claude-opus-4-8,
  so its recorded fast-mode calls keep theirs. Refreshing the list is a
  required step of every release.
- **The Fleet page no longer misses events stored while it opens.** An
  event stored after the page had loaded its time window and before its
  live stream connected appeared only after a reload or a range change.
  The page now loads the window's events once more when the stream first
  connects.
- **Switching the run drawer to another run closes the call that was
  open in it.** A call opened in the Prompts tab, or an event opened with
  "Open full detail →" or from its Fleet circle, stayed open under the
  next run's header, so one run appeared to hold another run's call. The
  next run now shows its own Prompts list or Timeline.
- **Opening a call in the run drawer keeps keyboard focus in the
  drawer.** Opening a call from the Prompts list, or with "View
  Prompts →", dropped focus to the page behind the drawer. Focus now goes
  to the call's "← Back to event list" button, so Enter returns to the
  call's row and Tab goes on into the call.
- **On Fleet, a second event circle of the same run opens its event.**
  After "← Back to run" from one event, clicking another circle of that
  run showed the run's Timeline instead of the event.
- **A run's Stop Agent state stays with that run.** After switching runs
  in the drawer, the next run showed the previous one's "Shutdown
  pending" or its failed stop's message, and a confirm dialog left open
  while browser Back switched runs would have stopped the other run. The
  next run now starts with its own button, and the dialog closes with the
  run it was opened for.
- **A run that ended while its drawer was closed no longer opens as
  active with a Stop Agent button.** The drawer showed the run as it had
  last read it. It now reads the run again each time it opens it, and
  shows the state and the button only once that answer is in.
- **A run open in two drawers no longer goes back to an older state.**
  With a run open in Fleet's drawer and in the per-agent swimlane's, a
  drawer that read the run again showed its own earlier read meanwhile,
  so a run already shown as closed was active, with its Stop Agent
  button, until the answer came. It now keeps showing the newest read of
  the run, whichever drawer made it.
- **The run drawer's state badge reads in both themes.** In the dark
  theme `closed` was almost the colour of the drawer behind it, and in
  the light theme every state's label was faint. Each label now has the
  readable shade of its colour that the event badges use.
- **More of the run drawer keeps keyboard focus.** "Open full detail →",
  its "← Back to run" and switching runs from inside the drawer dropped
  focus to the page behind it. Focus now goes to "← Back to run", back to
  the control that opened the event (with the Timeline where it was
  left), and to the next run's panel.
- **The OpenAI Agents SDK's double-count warning knows this machine by
  both its names.** The sensor warns when the SDK's OpenTelemetry spans
  also go to its own Flightdeck server, because the run is then counted
  twice. It said nothing when one address was written `127.0.0.1` and the
  other `localhost`.
- **A litellm stream closed with `aclose()` is reported when it closes.**
  It was reported only at the application's next model call, or when its
  session ended.
- **A block by `init(mcp_block_on_uncertainty=True)` reaches the
  server.** When no MCP policy could be fetched the sensor blocked the
  call as asked, but its `policy_mcp_block` event carried an empty
  `policy_id`, so ingestion refused it with a 400 and the block showed
  nowhere. It now carries `policy_id="local"`, as the sensor's own token
  limit does, and a reason that names the init argument instead of an
  allow list.
- **Provider errors litellm raises in place of the provider's own are
  classified as what the provider answered.** A Gemini stream refused at
  its first read (429, 500, 503) was filed as `other`, and a 404 from
  Hugging Face, or from Azure, Ollama or Voyage on older litellm releases,
  as a retryable `api_error`; they are now `rate_limit`, `api_error`,
  `overloaded` and `not_found`. litellm's own errors for a timeout, a
  prompt over the context window, a content policy and an unsupported
  parameter were `other` too, and are now `timeout`, `context_overflow`,
  `content_filter` and `invalid_request`.
- **A Claude Code sub-agent with a very long name keeps its session and
  calls over OpenTelemetry.** A name over 256 bytes made ingestion refuse
  the sub-agent's events; it is now cut to 256 bytes.
- **A LlamaIndex step that starts as its run ends leaves nothing behind.**
  It could open a child session that nothing ended, or keep its scope on
  the worker thread it ran on.
- On Windows without Git Bash, the Claude Code plugin no longer blocks
  every built-in tool call. Claude Code runs hooks in PowerShell on such a
  machine, where the enforcement gate's command was a syntax error, and a
  failing `PreToolUse` hook blocks the call there, with enforcement off
  too. The command now works in both kinds of shell, and a gate that
  cannot run lets the call through. A plugin hook also no longer counts as
  failed when Claude Code has stopped reading its output.
- The Claude Code plugin stays silent when another coding agent runs it,
  instead of recording that agent as Claude Code. Codex, GitHub Copilot
  CLI, Grok Build, Factory Droid and Cursor can load a plugin made for
  Claude Code; Grok Build does so as soon as Claude Code has it. Their runs
  could appear as Claude Code sessions with no tokens. VS Code's deprecated
  Local harness cannot be told apart and is still recorded.
- A Claude Code sub-agent that hands its report back and is resumed at once
  stays open, instead of being shown as ended while it runs on. One that
  Claude Code tells to hand its report back after it had stopped stays open
  too, so its last call counts toward its tokens. And a Claude Code call
  shows the model that was asked for when a fallback model answered.
- **An SDK call a litellm callback makes while a litellm call is in
  flight is policed and reported.** The sensor handed every OpenAI,
  Anthropic or google-genai SDK call made during a litellm call to the
  SDK untouched, so a call made by a litellm callback or guardrail (a
  `CustomLogger.log_pre_api_call` that asks a model something), by a task
  or thread started inside the call, or by a custom provider was
  reported by nobody, and a BLOCK policy did not stop it. Now only the
  provider request litellm itself sends through the OpenAI SDK for the
  litellm call passes through (the litellm call reports it, once); every
  other SDK call is checked against the policy when it is made, so a
  BLOCK refuses it before anything is sent, and lands as a call of its
  own, its content stored only when capture is on. litellm's own
  request is recognised through a client proxy that only forwards
  attribute lookups and calls too. Reported twice now, as the litellm
  call and as the SDK call: a litellm custom provider that sends its
  request through a patched SDK, and a client wrapper with a function of
  its own (a tracing `create`) between litellm and the SDK. The same
  applies to an Anthropic resource override on a `wrap()`-built client
  (a subclass whose `create` calls `super()`): an OpenAI or google-genai
  call it makes is now policed and reported.
- **A litellm `Router` streams through the sensor as it does without
  it.** With the sensor on, `Router.acompletion(stream=True)` returned
  the Router's header wrapper instead of its stream wrapper, a Gemini
  stream a sync Router call made could not be read with `async for`, and
  on litellm 1.83 and 1.104 a stream that failed before its first chunk
  raised `MidStreamFallbackError` to the caller instead of running the
  Router's fallbacks. The Router checks that a stream is litellm's
  `CustomStreamWrapper`, and the sensor handed it a stand-in. A litellm
  stream is now an instance of litellm's own class with litellm's
  attributes, read through the sensor, so a Router wraps it, falls back
  and sends a lazily-sent request as without the sensor, for
  `completion`, `acompletion`, `text_completion`, `atext_completion`,
  `responses`, `aresponses` and the embeddings calls alike. Each request
  a Router attempt sends is reported once: a call its fallback answers
  lands as the refused attempt's `llm_error` and the answer's
  `post_call`.
- **A SIGTERM the sensor holds back for `session_end` no longer waits
  for the program's blocking call.** When `session_end` took more than
  2 seconds (a slow control plane, or a signal that landed while the
  sensor's event queue was busy), the sensor's handler let the program
  run on and delivered the signal again once `session_end` was out. If
  that one delivery arrived just as the main thread went into a sleep, a
  socket read or a lock wait, Python acted on it only when that call
  returned, so the process lived on for as long as the call lasted (30
  seconds for a `time.sleep(30)`), where without the sensor it would
  have ended at once. The sensor now delivers the signal again every
  100 ms until it takes effect, up to the shutdown's 10.5-second limit,
  so the process ends by that signal within the limit. The same holds
  for SIGINT when the program set it to the default action; a handler of
  the program's own is still called once.
- **The run drawer's Prompts list keeps your place.** "← Back to event
  list" after opening a call returned the list to its top; it now
  returns to that call's row, where it was on screen (new calls that
  arrived at the top of a live run's list meanwhile do not move it),
  with keyboard focus on it. The drawer's tabs share one scroll area,
  so opening the Prompts tab after scrolling the Timeline showed the
  list part-way down, and a call opened from far down the list opened
  part-way down too. Each tab, the Timeline included, now opens at its
  own top the first time and where you left it after that, and a call
  opens at its top.
- **Event-type badges and MCP policy decision pills read at WCAG AA in
  both themes.** Each drew its label in its hue on a tint of the same
  hue, under AA (2.3:1 for START and END in both themes; in the light
  theme 2.5:1 for WARN, 2.9:1 for an Allow pill, 3.7:1 for LLM CALL,
  lower still on a focused or hovered row). The label now takes a shade
  of its hue that reads at 4.6:1 or better on every row it sits in (at
  rest, hovered, focused, a linked Live feed row, an active Events
  facet), wherever a badge is drawn: the Events page, the Live feed,
  both drawers (the run drawer's STREAM and ABORTED badges included),
  the Neighbors list, the Fleet sidebar's policy events and the
  Policies page's decision pills. The badges' tints and borders,
  and the swimlanes, charts and dots, keep their colours.
- **An embeddings call too big for one event keeps its input.** With
  capture on, an embeddings event over the 768 KiB event size limit was
  sent without any content: its vectors are numbers, which the size
  rule's string cut cannot shorten. From about 25 texts at OpenAI's
  default of 1536 dimensions (about 19 at google-genai's default of
  3072), on OpenAI, litellm and google-genai alike, the call's input
  was lost and the event read
  as one with capture off. The sensor now gives up the vectors first:
  `embedding_output` holds the size rule's marker in their place
  (`… [flightdeck: kept 0 of N bytes to fit the event size limit]`, N
  the size of the vectors' JSON), and the input is sent whole. An input
  over the limit on its own is cut as any other content is. Vectors
  returned as base64 strings are given up the same way, never cut in
  part alongside the input. Vectors that fit are stored as before, and
  `output_dimensions` still reports their count and dimension.
- **A litellm stream shows its caller what litellm shows.** The sensor
  asked litellm for `stream_options.include_usage` on every streamed
  call and hid the chunk that produced from a caller who had not asked,
  but litellm asks for usage itself on OpenAI's own base, so a caller
  lost the usage chunk litellm shows them; every `text_completion`
  chunk's `usage` changed from a zero `Usage` to `None`; and on litellm
  1.104 a stream made by `completion()` and read with `async for` raised
  for OpenAI-compatible bases and `include_usage: false`. The sensor now
  leaves litellm's `stream_options` and chunks alone and asks for usage
  where the request is final: at the OpenAI SDK for the providers
  litellm sends through it, taking out what the ask causes before
  litellm reads the stream; in the request body for the OpenAI-shaped
  providers litellm sends with its own HTTP handler; and not at all for
  the others, whose usage comes from litellm's own record of the stream.
  The ask is decided on the body actually sent, with the caller's
  `extra_body` merged over the arguments as the SDK and litellm merge it,
  so a caller's `extra_body` `stream_options` no longer turns the ask off
  and leaves litellm's own count in the `post_call`. An explicit
  `include_usage: false` is sent to the provider as `true` and the usage
  chunk is removed before the caller's layer reads it, so the caller
  still sees no usage and the call is metered with the provider's
  counts. A call reports the provider's counts or the estimate, never a
  count litellm worked out itself; the estimate remains only where none
  of these has the provider's counts (an OpenAI-shaped own-handler call
  on litellm 1.83 whose `stream_options` does not ask for usage, one
  whose `stream_options` asks while its `extra_body` refuses, and
  `atext_completion` off the SDK). With capture on, the stored response
  of a stream litellm sent through the OpenAI SDK carries the provider's
  counts: litellm's own `usage` where it has them, else the usage object
  the provider returned.
- **A direct OpenAI stream's chunks keep their set fields.** When the
  sensor asks for usage, OpenAI sets `"usage": null` on every chunk; the
  sensor now takes it out of each chunk it hands on, so `to_dict()` and
  `model_dump(exclude_unset=True)` match the stream without the sensor.
- **A litellm stream that sends its request at its first read reports a
  call only when it does.** `text_completion` on a legacy completions
  model and Gemini's routes reported a `pre_call` and a `post_call` at
  the call even when never read. They now report when the request
  leaves, and one made with no session finds its session at the first
  read (a blocking one refuses it with nothing sent).
- **An Anthropic stream manager reports exactly the requests it sends.**
  `messages.stream()` / `beta.messages.stream()` emitted their
  `pre_call` when `stream()` was called, so a manager never entered left
  a `pre_call` with no `post_call` for a request that was never sent.
  The policy check and the `pre_call` now run when the manager is
  entered, where the request goes out: a BLOCK or the kill switch
  refuses the entry before anything is sent, so `BudgetExceededError`
  and `DirectiveError` come from the `with` (see Changed). The rest of
  the request is decided at entry as well: a manager reports to the
  session active when it is entered, so one kept across `teardown()` and
  a new `init()` reports to the new session, and one entered with the
  sensor torn down goes to the SDK untouched, where its `post_call` went
  to the ended session and was lost; a DEGRADE applies when it is in
  force at the entry, so one lifted between `stream()` and the entry no
  longer sends the degraded model, and the `pre_call` names the model
  the caller asked for, as a plain call's does. A stream helper called
  with no session active (a wrapped client between `teardown()` and the
  next `init()`, an Anthropic class patch, or an OpenAI resource the
  class patch handed out under an earlier session) now returns the
  sensor's manager too, so its entry is policed and reported under the
  session active then; before, it returned the SDK's own manager, which
  sent its request unpoliced and unreported under any session. Entering
  a sync manager a second time (or its copy) sends a second request, as
  the SDK's does, and the sensor reports it; before, the second entry
  read an empty stream silently. A second entry of an async manager
  raises the SDK's `RuntimeError`, as without the sensor, and reports
  nothing. A copy of an Anthropic 2.x stream made before reading it now
  raises `httpx.StreamConsumed` when read after the original, as the
  SDK's copy does, instead of reading empty. A litellm call that asks to
  stream but gets a whole response back (`responses(stream=True,
  mock_response=...)`) now hands back that response, reported as the
  plain call it was, where it handed back a stream guard.
- **A stream helper's manager behaves as the SDK's.** The manager the
  sensor returns for OpenAI's `chat.completions.stream()` /
  `responses.stream()` answered both `with` and `async with`, so an
  `async with` on a sync client's manager failed with an
  `AttributeError` instead of the SDK's `TypeError`; Anthropic's
  `messages.stream()` manager could be iterated before it was entered,
  which the SDK's cannot, and reading an attribute on it sent the
  request; copying an OpenAI manager recursed until it failed. Each
  manager now has the SDK manager's protocol and name and nothing more,
  so `hasattr`, `async with`, `with` and iteration behave and fail as
  without the sensor (the same exception, at the same moment). The
  stream `litellm.completion` / `acompletion` return with `stream=True`
  now iterates both ways, as litellm's own. A deep copy or a pickle of
  what these paths return does what it does to the SDK object it stands
  for. A shallow copy of a manager is the manager itself, and a shallow
  copy of a stream shares its call, so the call is still metered once.
  One exception: a copy of a Gemini stream from litellm, made before the
  stream is read, now sends a request of its own, as it does without the
  sensor, and is reported as a second call; v0.11.0 sent one request for
  both. One difference from the SDK is left: an OpenAI sync client's
  streaming view, whose deep copy works and whose pickle raises
  `PicklingError` where the SDK's raise `TypeError`. A BLOCK still stops
  every form before a request is sent.
- **An event holding a NaN or an infinity is no longer lost.** A reply
  the SDK parsed with a `NaN` or `-Infinity` in it (an OpenAI-compatible
  server's logprob, a tool call's arguments), or a sub-agent hand-off
  whose state held one, was written as `NaN` / `Infinity`, which is not
  JSON: ingestion rejected the whole event, its token counts and
  metadata included. Such content is now left out with one warning, as
  for any object JSON cannot write, and the event arrives; a sub-agent
  message body holding one is dropped and its session event sent.
  Nothing is rewritten to `null` or a string the provider did not send.
- **An embeddings call with `encoding_format="base64"` reports its true
  dimension.** The API returns each vector as a base64 string then, and
  `output_dimensions.dimension` reported the string's length (8,192 for
  a 1,536-value vector) while the stored vector was the string's
  characters as a list. The dimension is now the number of float32
  values the string decodes to, decoded as the SDK decodes it, and the
  vector is stored as the string the provider returned, an empty one
  included (OpenAI and litellm).
- **The warning for a provider body that did not parse says so.** A raw
  view's response that the SDK could not parse was reported as content
  that "holds UnreadableResponse, which cannot be written as JSON"; the
  warning now names the event type and the provider and says the
  provider's response body did not parse.
- **A call through an SDK's raw view stores the reply and the served
  model.** With prompt capture on, a call made through
  `with_raw_response` (OpenAI chat, Responses and their `.parse()`, and
  Anthropic `messages` / `beta.messages`, sync, and async on anthropic
  0.x) stored the SDK wrapper's own attributes as the response, such as
  `{"_stream": false, "retries_taken": 0}`, so the Prompts tab showed
  those instead of the model's reply, and the call's `model` was the
  one requested rather than the one that served it. LangChain's
  `ChatOpenAI` and `ChatAnthropic`, and LangGraph and Deep Agents
  through them, and CrewAI's native OpenAI provider make their calls
  this way. The sensor now reads the reply the wrapper holds, so the
  call stores the same content and reports the same model, tokens,
  stop reason and tool calls as a plain call with the same reply, and
  the caller's own `parse()` is unchanged. A streaming-view response
  parsed with `parse(to=...)` is reported from its reply the same way.
  A raw response whose body does not parse is reported on the pre-call
  estimate and sent without its content, with one warning; no response
  is ever stored as an object's attributes or its string form.
- **A plain Anthropic call reports its request id.** A
  `messages.create()` call returned without its response headers had no
  `provider_metadata.request_id`, while the same call through the raw
  view had one. It now reports the request id the SDK stamps on the
  message, as a plain OpenAI call does.
- **Keyboard focus shows on the Policies page's tabs and on the Block on
  uncertainty switch.** Their focus ring used a colour token no theme
  defines, so it did not draw at all. It now draws in the accent, its
  gap in the colour of the surface behind it. The active tab has its own
  background on the tab list. The "Deny · interactive" pill in the
  entry table takes the accent like its siblings take their colours,
  with text that reads at 4.6:1 in a row at rest. The entry dialog's
  Decision and Enforcement selects share its text fields' surface.
- **The Policies page's fields, chips and panels show their background.**
  They used a colour token no theme defines, so they drew with no
  background. On the MCP Protection tab that covered:
  - the audit log's date filters, event-type chips, expanded payload
    and hovered row;
  - the policy mode control;
  - the entry table's search and hovered rows;
  - the resolve panel's input and result;
  - the scope picker's search and highlighted option;
  - the entry dialog's fields, preview and code samples.

  The page's tab list was affected too. All of them now use the
  elevated surface the rest of the dashboard uses.
- **The Prompts tab's text reads at WCAG AA (4.5:1) in both themes.**
  Labels such as `tool result`, argument names, counts, `(empty)`
  notes, call ids and the token line; tool names; the role badges
  (`user`, `assistant`, `model`, `system`, `tool`); the `stderr` label;
  and the keys, strings, numbers and `true` / `false` / `null` of every
  JSON view measured as low as 2.3:1. They now use text-safe shades of
  the same hues that read at 4.6:1 or better, so the tab looks the same,
  and badges keep their tint and border. The light theme's secondary
  text is a shade darker (`#6c6c75`), which raises it on every page.
  The "No content was recorded" and "Prompt capture is not enabled for
  this deployment." messages, a session signal's Prompts tab, the times
  in a run's Prompts list, and the embeddings viewer's notes and "Show
  full input" toggle read the same way. The event-type badges in a
  run's Prompts list keep the look every event-type badge shares.
- **The Prompts tab shows an OpenAI call's tool calls.** In the Rendered
  view an OpenAI chat assistant message that called a tool showed only
  `(empty)`: the tool's name and arguments were missing, and the `tool`
  message after it did not say which call it answered. Each call in
  `tool_calls` (and a legacy `function_call`) now shows in a box with
  the tool's name and its arguments as fields, as an Anthropic
  `tool_use` block does, after the message's text when it has some;
  arguments that are not valid JSON show as written, and several calls
  show one box each. A tool's reply is labelled `tool result` with the
  name of the call it answers; when the call is not in the list, the
  name the reply carries, else the call's id. A Responses
  `function_call_output` names the `function_call` it answers. litellm
  calls in the OpenAI format show the same way. The JSON view still shows
  each message as the provider received it.
- **A call whose system prompt is a list of content blocks keeps its
  captured content.** An Anthropic call given `system` as a list of
  blocks, the form prompt caching uses
  (`system=[{"type": "text", "text": ..., "cache_control": {...}}]`),
  was stored without any of its content under `capture_prompts`: the
  worker could read `system` only as text, and the Prompts tab said no
  content was recorded. The list is now stored as the provider received
  it (a new `event_content.system_blocks` column, migration 000038),
  `GET /v1/events/:id/content` returns it as `system_prompt`, a list
  where it was a string, and the Prompts tab shows its blocks, a block
  that carries `cache_control` marked `cache_control · ephemeral`. An
  OpenTelemetry GenAI framework's system instructions are stored as
  their list of parts the same way, rather than as JSON text. Rows
  stored before this change are not migrated: they keep returning their
  system instructions as JSON text (plain-text instructions with their
  quotes), and new rows return the list.

- **A call given `NOT_GIVEN` or `omit` keeps its event under
  `capture_prompts`.** An Anthropic or OpenAI call with an argument set
  to the SDK's "not given" sentinel lost its whole `post_call`, tokens
  included, because the sentinel could not be written as JSON: Google
  ADK's `AnthropicLlm` passes `tools=NOT_GIVEN` for an agent with no
  tools, and the OpenAI Agents SDK's `OpenAIChatCompletionsModel`
  `tools=omit`. Such an argument is now stored as not given. And an event
  whose captured content still cannot be written as JSON is sent without
  its content, with a warning, instead of being dropped.

- **A stop logs no error for the work it cuts short.** Stopping
  `flightdeck` within a second or two of its start could log `ERROR
  clearing stale session sequences failed … context canceled` from the
  workers, and every such stop logged two warnings from the query API
  (`pricing table sync at boot failed; retrying in the background` and
  `ensure global mcp policy at boot failed`). A stop that landed inside
  one of the workers' reconciler passes (every 60 seconds by default)
  logged `ERROR reconciler error` and `ERROR orphan reaper error`.
  Nothing had failed: the stop had cut that work short. Such a cut is
  now logged at debug level only and the service stops; work that fails
  while the server runs is logged as before.
- **Sensor: a client kept across `teardown()` and a new `init()` reports
  to the new session.** An application that ends a sensor session and
  starts another in the same process, reusing its clients and models,
  lost the second session's calls or sent them to the first. A
  `ChatAnthropic` (and any Anthropic client's `with_raw_response` view,
  which langchain-anthropic sends every request through) reported
  nothing in the second session. An `OpenAI` client, a `ChatOpenAI`, a
  client handed to litellm and a client returned by
  `flightdeck_sensor.wrap()` kept reporting to the session that had
  ended, so their calls never landed, and while the sensor was torn
  down they were still policed by that session's policy and their
  streamed chat requests still carried the sensor's `stream_options`.
  Every call now reports to the session active when it is made, with
  that session's capture setting, and with the sensor torn down it goes
  to the provider untouched; nothing needs rebuilding. An SDK object
  first touched while the sensor is unpatched (before the first
  `patch()`, or between `teardown()` and the next `patch()`: a
  `ChatOpenAI` built then, a `ChatAnthropic` first called then) is still
  not metered. A call made on another thread while `init()` is starting
  the session now goes to the provider untouched instead of reporting to
  a session whose `session_start` had not been sent. `teardown()` now
  unregisters the session's `atexit` callback and puts back the SIGTERM /
  SIGINT handlers it replaced, so starting and ending sessions in turn no
  longer keeps every ended session alive or grows a chain of signal
  handlers, and an `init()` that fails (`FLIGHTDECK_UNAVAILABLE_POLICY=halt`
  with the control plane down) closes what it opened, so it can be
  retried. A sensored async call looks like the SDK's own at the call
  (`inspect.iscoroutinefunction` answers alike, and a missing or unknown
  argument raises when the call is made, as the SDK's does) (D281).

- **Sensor: an iterator passed as a call's argument reaches the
  provider.** With a session active, a generator (or any other
  iterator) given as `messages`, `system` blocks, `tools`, a Responses or
  embeddings `input`, or a message's `content` was read by the sensor's
  token estimate before the SDK read it, so the provider received an
  empty list. The SDKs type these arguments `Iterable`, and without the
  sensor the request arrived intact. The sensor now reads each iterator
  once into a list for itself and hands the SDK an iterator over the
  same items. The request is the one the caller sent, the estimate
  counts its items, the stored content holds what the SDK sent (also
  where it reads an argument twice, as the OpenAI SDK's chat `parse()`
  does with `tools`), and an iterator that raises midway raises from the
  SDK where it would without the sensor, after the policy check. A dict
  view, set, deque or range given for such an argument is now stored as
  the list the SDK sends instead of being dropped (D283).

- **Sensor: a reply object passed back to the SDK is stored as the JSON
  the provider received.** A tool-use loop appends the model's reply to
  the conversation as the SDK returned it: an OpenAI
  `ChatCompletionMessage` and its tool calls, Responses output items, or
  Anthropic content blocks. The event of such a call went out without its
  content, because those objects cannot be written as JSON as they are.
  Responses output items were stored with fields the SDK did not send.
  The sensor now reads each pydantic model the way the SDK writes it into
  the request, so the stored content and the estimate hold the JSON that
  was sent, and the SDK still gets the caller's own objects. Nothing is
  stored as an object's string form. The request side of the content is
  also copied when the call is handed to the SDK: the event is written
  later, and a loop that appended the reply to the list it had sent, or
  changed it while a stream was open, made the stored content show
  messages that call never sent. OpenAI pre-call estimates for tool-use
  loops rise to the real size of the conversation (a passed-back
  `ChatCompletionMessage` counted as a bare message), so a pre-call
  budget threshold can trip earlier than before (D285).

- **Sensor: Anthropic's `messages.stream()` sends and stores what the
  SDK's own does, and a sensored sync method looks like the SDK's.** The
  sensor called the SDK's `stream()` only when the manager was entered.
  On anthropic 0.86, which builds the request when `stream()` is called,
  a change made to `messages` in between was sent with the sensor and
  not without it. A sync `stream()` with a missing or unknown argument
  raised when the manager was entered instead of at the call. The sensor
  now calls the SDK's `stream()` when the caller does, hands the SDK the
  caller's own arguments unless one holds an iterator, and stores the
  request the provider received on every release. A sync method of a
  client from `wrap()`, and of an OpenAI client under `patch()`,
  reported `(**kwargs)` as its signature, with the sensor's docstring
  and module; it now introspects as the SDK's (D286).

- **An embeddings call given token ids shows them as one input.** The
  embeddings API takes one input as a list of token ids, and several as
  a list of token-id lists. In the run drawer, an expanded embeddings
  row showed the token-id input `[101, 202, 303]` as three inputs of
  one number each, and `[[1, 2, 3], [4, 5, 6]]` as two inputs reading
  `123` and `456`. A token-id input now shows as one input labelled as
  token ids, with its count (`3 tokens`) and the ids as a
  comma-separated sequence (a long one cut, with **Show full input**); a
  list of token-id lists as one input per list, each with its own count
  and cut the same way, with one **Show full inputs** for the whole
  list; and a stored input of any other shape (an empty list, a list
  mixing text and numbers, an object) as its JSON.

- **A Claude Code session on a 1M-context model shows one model, not
  two.** Claude Code's hooks name the model with a context-window tag
  (`claude-opus-5-5[1m]`) and its model calls without one, so the
  session's model alternated between the two names and the model filter
  listed both. The workers now drop the tag from a Claude id; the id as
  sent stays in the event's requested model. Rows stored before the
  upgrade keep the tag.

- **A Claude Code sub-agent that is resumed or interrupted is reported as
  it ran.** One that had handed its report back, was resumed and then
  answered in plain text sent the old report again. The message a
  sub-agent was resumed with was missing from its new start, and one
  resumed after a `claude --resume` showed the prompt it was first given
  instead: Claude Code writes the message a moment after the hook runs, so
  the plugin now waits for it, at most a second. The `SubagentHandback`
  call was listed after the end of the sub-agent's session and now comes
  before it, as does any other tool event sent late. A sub-agent cut off by
  an interrupt, or stopped with `TaskStop`, stayed active until it went
  stale, because Claude Code reports no stop for it; the plugin now ends
  its session, with `end_reason` `interrupted`, and the dashboard shows
  it: `closed · interrupted` in the run drawer and in its parent's
  Sub-agents tab, `run ended · interrupted` in the Timeline.

- **A Claude Code sub-agent that is ending as its session closes still
  ends, and ends once.** Claude Code can kill the hook that is reporting a
  sub-agent's end when it exits; the end was then never sent, and the
  sub-agent stayed active until it went stale. The plugin's last process of
  the session now waits for that hook, at most three seconds, and sends the
  end itself when the hook is gone. An end sent twice, because the server
  had stored it but answered too late, was listed twice; it is now stored
  once.

- **The Temporal example in the sensor README works.** It called `init()`
  in the workflow, where Temporal's sandbox refuses it
  (`RestrictedWorkflowAccessError`). It now calls it in the activity,
  hashes the namespace with the Workflow ID, ends the session when the
  activity ends, and shows the worker setting and the id to use when
  activities run in parallel. ARCHITECTURE.md has a new part, "Durable
  execution": the identifier that keeps one session in Temporal, Prefect
  and Airflow, where `init()` goes, why a session needs one process at a
  time, what a retry does to the token counts, and how to keep an engine
  from retrying a run that was stopped.

- **The Analytics chart "Parent × Child Role Breakdown" counts each
  parent's own sub-agents**: their tokens, their number and the time to the
  first one (`GET /v1/analytics` grouped by `parent_session_id`) were taken
  one level too low, from the sub-agents' own sub-agents, so a parent whose
  sub-agents had started none showed 0 tokens and 0 children and had no
  latency.
- **The agent drawer's Runs tab gives no reason for an end that is
  over.** A run that had ended and was resumed read "Active normal_exit":
  its state now beside the reason of its earlier end. The reason now
  shows on closed runs only.
- **A streamed litellm call has its cost.** A `litellm.completion` or
  `acompletion` call with `stream=True`, a Router's too, was stored with a
  reported cost of $0 whenever litellm knows the model's price, so it added
  nothing to the estimated cost and was not listed as unpriced either.
  litellm puts a figure on the stream when it opens, before the first
  token, and the sensor took it for the call's cost. A streamed call now
  reports the cost its last chunk carries, which litellm 1.113 puts there
  when the stream shows its usage. When no chunk carries one, the call
  reports no cost and the server's estimate prices it, as it does a call
  through any other SDK. That estimate is at list price: a price you gave
  litellm yourself, for a call or a Router deployment, counts on a stream
  only when a chunk carries the cost. With litellm 1.113,
  `stream_options={"include_usage": True}` makes it do so. An answer from
  litellm's cache reports $0, and so does a free call: one priced at zero,
  or one to Ollama, Lemonade or Hugging Face without a price of its own,
  which litellm bills at nothing.

- **A warning or a degrade the server ordered says what happened.** The
  event the sensor sends for it named the degraded model as the model
  degraded from when the sensor had already swapped a call itself, and its
  reason read like "Token usage 15/None (1500%)", with `token_limit`
  missing. `from_model` is now the model your code asked for, and
  `token_limit` and the reason carry the limit of the policy the sensor
  fetched when the session started. When it fetched none, because the
  policy was created later, the event names no limit and no percentage.
- **The dashboard's live feed no longer misses the events of a server's
  first moment.** The feed's connection was opened before the server had
  begun to listen for changes. An event stored in between, in the second
  after a start or a restart, was saved but not shown on the Fleet page
  until the session's next event or a reload. The connection now opens
  once the server listens. While it does not, `GET /v1/stream` waits up to
  10 seconds and then answers 503, and the dashboard tries again.

## v0.11.0 — 2026-11-15

Choosing a port is one flag: `flightdeck --port 4100` serves on port
4100 of this machine only, with the development token, as the default
port does, and `flightdeck --public` lets other machines in on every
network interface (`--public --port 4100` for another port). A
`--public` server refuses the development token and creates an access
token on its first start, and whoever can reach the server can read
that token, so open it only on a network you trust, or put it behind a
proxy that authenticates. Flightdeck and Claude Code find each other on
any port: a server for this machine only that starts while Claude Code
reports to another address here logs a line saying so, with the command
that points it here; `flightdeck connect claude-code` reports to the
Flightdeck it finds running; and when none runs yet, it says how to
start one. A Claude Code too old to connect is told to run
`claude update` instead of failing on an unknown option. In the sensor,
LangGraph shows more of an application's structure as child sessions:
the Runnable and `ToolNode` nodes of a graph you build, a graph run
started inside another (a compiled graph used as a node, an agent
invoked from a tool), and each Deep Agents `task` sub-agent. The
plugin's code is unchanged; its marketplace entry moves to this
release, so plugin users update with
`claude plugin update flightdeck@flightdeck-plugins` (marketplace
installs do not update themselves).

**Upgrade notes**

- **`--listen :<port>` now serves this machine only.** `--listen
  :<port>` and `FLIGHTDECK_LISTEN=:<port>` bind `127.0.0.1:<port>`,
  where they bound every interface, and a start with such an address
  logs a warning. A container started with
  `-e FLIGHTDECK_LISTEN=:<port>`, or a manifest that passes
  `--listen :<port>` as its command or arguments (as v0.10.0's image
  and chart did), is no longer reachable from outside the container,
  while `flightdeck health` inside it still reports healthy (without a
  supplied dashboard token; with one it does not start, below): write
  `0.0.0.0:<port>`, or use `--public`. The published image and the
  Helm chart now set `0.0.0.0` themselves and serve as before.
- **`:<port>` with a supplied dashboard token stops the start.** A
  host-less listen address beside a supplied dashboard token
  (`FLIGHTDECK_DASHBOARD_TOKEN_FILE` or `FLIGHTDECK_DASHBOARD_TOKEN`)
  ends every start with exit status 2 and the forms to write. That is
  a container or a manifest with a token secret (the chart's
  `dashboardTokenSecret`, `-e FLIGHTDECK_DASHBOARD_TOKEN_FILE`) that
  passes `--listen :<port>` or `FLIGHTDECK_LISTEN=:<port>`, which then
  fails every start (a crash loop under Kubernetes), and an instance
  behind a reverse proxy on the same machine started that way.
  `--listen 0.0.0.0:<port>` or `--public` serves other machines with
  the supplied token; `--listen 127.0.0.1:<port>` keeps it on this
  machine, where a reverse proxy on the same machine then serves the
  development token.
- **`flightdeck` now reads `FLIGHTDECK_PORT` and `FLIGHTDECK_PUBLIC`.**
  A `FLIGHTDECK_PORT` left over from the separate services (v0.8.0's
  compose file set it to `8080` and `8081`), which v0.10.0's binary
  ignored, moves the binary to `127.0.0.1:<that port>`, and next to
  `FLIGHTDECK_LISTEN` (which the published image sets) it stops the
  start with exit status 2, as `FLIGHTDECK_PUBLIC` does there: remove
  it. A Kubernetes service link's value (`tcp://…`) is ignored.
- A `--listen` host name that resolves to a loopback address
  (`ip6-localhost`, or a machine's own name that `/etc/hosts` maps to
  `127.0.1.1`) now stops the start: write `--port <port>` or
  `--listen 127.0.0.1:<port>` for this machine only, or
  `--public --port <port>` or the machine's address to serve other
  machines.
- `localhost.:<port>` and a zoned loopback address (`[::1%lo]:<port>`)
  now run as this machine only: with the development token and the
  Host check on, and a supplied dashboard token is ignored there.
- `flightdeck connect` has a new exit status, 5: the agent is too old
  for what was asked, so running the command again fails the same way
  until the agent is updated. A script that retries a failed connect
  should not retry on 5. An older Claude Code with the plugin installed
  from inside it, asked to connect with no `--server` or `--port`, is
  already connected and exits 0.
- A LangGraph application shows more child sessions than before, and
  its tree changes: the `pre_model_hook` and `post_model_hook` nodes of
  a `create_react_agent` no longer open a child; a graph invoked inside
  a node opens a child of its own under the node's, and the inner
  graph's nodes nest under that child, where they had the sensor's
  session as their parent; and a compiled graph used as a node opens
  one child for its run, with its nodes under it.

### Added

- **`--port` runs Flightdeck on another port, and `--public` lets other
  machines in.** `flightdeck --port 4100` (or `-p 4100`, or
  `FLIGHTDECK_PORT=4100`) serves on `127.0.0.1:4100`: this machine only,
  with the development token, as the default port is. `flightdeck
  --public` (`FLIGHTDECK_PUBLIC=true`) serves every network interface,
  `0.0.0.0:4000`, and `--public --port 4100` does so on port 4100; the
  server then refuses the development token and creates an access token
  on its first start, as `--listen 0.0.0.0:4000` does. `--listen` stays
  for one specific address and cannot be combined with either: given
  together they stop the start with a usage error that names both, as do
  `FLIGHTDECK_LISTEN` and `FLIGHTDECK_PORT` or `FLIGHTDECK_PUBLIC` set
  together with no flag deciding. A port outside 1 to 65535 is refused
  with what to pass. A `FLIGHTDECK_PORT` that Kubernetes sets for a
  Service named `flightdeck` (`tcp://…`) is read as unset, so such a
  namespace's pods start as before. `flightdeck health` takes the same
  flags and variables and finds the instance they describe (D277).
- **LangGraph: Runnable and `ToolNode` nodes of a graph you build open
  child sessions.** A node whose action is a Runnable (`RunnableLambda`,
  `RunnableCallable`, an LCEL pipe, a `ToolNode` you add) now opens a
  child session each time it runs, as a function node does, with its
  role from the node name (an unnamed Runnable node takes the name
  LangGraph gives it, its `get_name()`). The Runnable is wrapped in a
  delegating `RunnableCallable` that hands the node to the Runnable's
  own `invoke`, `ainvoke` or `astream`, so each step keeps its own sync
  or async dispatch (a chat model in a pipe still gets `ainvoke` on the
  loop), and stream output, `Send` fan-out, `Command` returns,
  interrupts, the tool runtime a `ToolNode` is given, sub-graph
  detection and node-timeout checks are unchanged; `astream_events` is
  too, except that an LCEL pipe node shows one more `RunnableSequence`
  run, since the wrapper keeps LangGraph from flattening the pipe's
  steps into the node's run. The nodes `create_agent` and
  `create_react_agent` register (the model call, the tool execution,
  middleware and model hooks) open none: they are the agent's own steps,
  not sub-agents, so a `create_react_agent` `pre_model_hook` or
  `post_model_hook` no longer opens one either.
  `langgraph_agent_node_pattern` narrows every node shape (D276).
- **LangGraph and Deep Agents: a graph run started inside another opens
  a child session.** A run of a compiled graph that starts inside
  another graph run or inside a child (a compiled graph used as a node,
  bound or with graph fallbacks; a graph or an agent invoked from a node
  or a tool) opens one child, named after the run (`run_name`, else the
  graph's name, else the node it runs in unless that node is one of
  `create_agent`'s or `create_react_agent`'s own steps, else
  `subgraph`), with its input and its final state as the messages under
  `capture_prompts`, nested under the child it runs in; a top-level run
  opens none. An application on the functional API (`@entrypoint`) is
  covered too. Deep Agents gets one child per `task` sub-agent run,
  named after the sub-agent, parallel calls and `CompiledSubAgent`s
  included, with no Deep Agents import. A compiled graph used as a node
  gets that one child, and a graph invoked from a hand-built node opens
  a child under the node's, where its nodes nest. The child ends with
  `state=error` when the run raises or is cancelled, and closes normally
  on an interrupt (a resume opens a new one) and on a stream closed
  before its end, the event loop's own close at shutdown included.
  `langgraph_agent_node_pattern` narrows nodes, not graph runs. A
  `RemoteGraph` run opens none (D278).
- **The server and `flightdeck connect` find each other on another
  port.** Run `flightdeck --port 4100`, then `flightdeck connect
  claude-code`, and the plugin reports to port 4100. A server for this
  machine only (the default, or `--port`) records the address it listens
  on in its data dir (`instance.json`, no token in it, gone once it
  stops), and `flightdeck connect` reads it from the same data dir
  (`--data-dir`, `FLIGHTDECK_DATA_DIR`, else the default): a new
  connection reports to the Flightdeck it finds running, and a
  connection to an address on this machine where nothing answers is
  pointed at it, in a plan that says why. The file counts only when its
  process runs and the address answers as a Flightdeck; a server beyond
  this machine is never probed and a connection to one is kept.
  `flightdeck connect claude-code --port 4100` is short for `--server
  http://localhost:4100` (D280).
- **The server says when Claude Code reports somewhere else.** On
  this machine only, a start on one port while the plugin reports to
  another logs one line with both addresses and the command:
  `Claude Code reports to http://localhost:4000, not to this server at
  http://localhost:4100: its sessions are not recorded here. To report
  here, run: flightdeck connect claude-code --port 4100`. The check
  runs beside the start and never delays it, the `claude` it runs gets
  none of the server's `FLIGHTDECK_` variables, and a `--public` or
  `--domain` server does not run it.
- **`flightdeck connect` says when nothing runs yet.** Connecting to an
  address on this machine where no Flightdeck answers still connects
  (the installers do it before the first start), and the plan and the
  closing lines add one line: no Flightdeck answers at
  `http://localhost:4000` yet, `flightdeck` starts it (`flightdeck
  --port 4100` for another port), and sessions are recorded from then
  on. `flightdeck connect` says the same of a connected agent, or names
  the Flightdeck running here and the command that points the agent at
  it.

### Changed

- **`--listen :4000`, a port with no address, now serves this machine
  only.** It binds `127.0.0.1:4000`, as `--port 4000` does, where it
  used to bind every interface and so silently refused the development
  token and opened the server to the network. To serve other machines,
  say so: `--public` (with `--port` for another port) or `--listen
  0.0.0.0:4000`, or one interface's address (`--listen 10.0.0.5:4000`).
  `FLIGHTDECK_LISTEN=:4000` changes the same way, and every start with a
  host-less address now logs a warning that says so. A container started
  with `-e FLIGHTDECK_LISTEN=:<port>`, or a manifest that passes
  `--listen :<port>` as its command or arguments, is no longer reachable
  from outside the container while `flightdeck health` inside it still
  reports healthy (without a supplied dashboard token; with one it does
  not start, below): write `0.0.0.0:<port>`. The Docker image now sets
  `FLIGHTDECK_LISTEN=0.0.0.0:4000` and the Helm chart passes `--listen
  0.0.0.0:<port>`, so both serve as before. A host-less address beside a
  supplied dashboard token (`FLIGHTDECK_DASHBOARD_TOKEN_FILE` or
  `FLIGHTDECK_DASHBOARD_TOKEN`) is refused at every start with exit
  status 2 and the forms to write, instead of falling back to the
  development token: a container or a manifest with a token secret (the
  chart's `dashboardTokenSecret`) that passes `:<port>`, and an instance
  behind a reverse proxy on the same machine started that way. `--listen
  0.0.0.0:<port>` or `--public` serves the supplied token; `--listen
  127.0.0.1:<port>` keeps it on this machine, with the development
  token.
- **A `--listen` host name that resolves to loopback now stops the
  start.** A name that is not `localhost` and binds a loopback address
  (`ip6-localhost`, or a machine's own name where `/etc/hosts` maps it
  to `127.0.1.1`, as Debian and Ubuntu do) used to run in the mode of
  an address beyond this machine, with the Host check off, on a socket
  only this machine reaches. The start is now refused with what to
  write: `--port <port>` or `--listen 127.0.0.1:<port>` for this
  machine only, `--public --port <port>` or `--listen <this machine's
  address>:<port>` to serve other machines.
- **`localhost.:<port>` and a zoned loopback address (`[::1%lo]:<port>`)
  now run as this machine only**, as `localhost` and `[::1]` do: with
  the development token and the Host check on, where they ran with a
  minted token and the Host check off. A supplied dashboard token is
  ignored there, with the warning it already got on a loopback address.
- **The start-up messages say how to choose.** The help text and the
  start-up block say that whoever can reach a `--public` server can read
  its dashboard token, so open it only on a network you trust, or put it
  behind a proxy that authenticates. A port already in use names the
  flags for the next one, `--port 4001` on this machine.

### Fixed

- **`flightdeck connect claude-code` says what to do on an older Claude
  Code.** On a Claude Code without `claude plugin configure` (2.1.283
  among them) it failed with `unknown option '--json'`, and the
  installers advised running it again later, which failed the same way.
  It now checks, from Claude Code's own help, that the commands it runs
  are there before it changes anything. On an older Claude Code
  `flightdeck connect` lists it as `too old`, and a connect (with
  `--dry-run` or `--yes` too) changes nothing, says to run `claude
  update` or to install the plugin from inside Claude Code with the two
  `/plugin` commands, and exits with the new status 5. `--detected`
  reports such an agent as `outdated`, and the installers then ask
  nothing and print one line: update it, then run `flightdeck connect
  claude-code`. An older Claude Code with the plugin already installed
  from inside it (the two `/plugin` commands) counts as connected:
  `flightdeck connect claude-code` then says it is already connected,
  changes nothing and exits 0 (with `--server` or `--port`, which need
  `claude update`, it exits 5), and one whose plugin is installed but
  turned off is told to turn it on with `/plugin`. A
  step Claude Code refuses as an unknown command or option says the
  same, with the version. `--remove` now works on an older Claude Code
  too: it no longer reads the plugin's options, which such a version
  refused, so removing an installed plugin failed (D279).
- **LangGraph: a child session opened inside another nests under it.**
  Every LangGraph child named the sensor's session as its parent, also
  for the nodes of a graph invoked from inside a node; a child now has
  the child whose work it runs in as `parent_session_id` (for those
  nodes, the child of the inner graph's run, itself under the node's).
  Each node runs in its child's sub-agent scope.
- **LangGraph: generator node functions work under the sensor.** A node
  function that yields (a sync or async generator) failed with
  `InvalidUpdateError` once patched, because the wrapper hid from
  LangGraph that it streams; such nodes are now registered untouched and
  open no child session.
- **LangGraph: an interrupted node's child session closes normally.**
  `interrupt()`, a `Command` sent to the parent graph and LangGraph's
  other control-flow exceptions ended the node's child with
  `state=error`; they now close it, and resuming the run opens a new
  child for the node it runs again. An async node whose task is
  cancelled (a node timeout, a failed parallel node, which LangGraph
  cancels twice) ends its child with `state=error` instead of leaving it
  open. A node exception whose text cannot be rendered ends the child
  with its type alone and still propagates.
- **LangGraph: async nodes post their child session's start and end off
  the event loop.** The two synchronous posts ran on the loop and held
  every other task of the run for their round trip; they now run on the
  loop's executor, queued apart from the node's task so a cancellation
  cannot drop them, and the session's end waits for them. Sync LangGraph
  code run on an event loop's thread (a sync `invoke` inside a
  coroutine) queues its children's posts the same way instead of making
  them there.

## v0.10.0 — 2026-11-15

`flightdeck connect` connects a coding agent to Flightdeck in one
command, starting with Claude Code: `flightdeck connect claude-code`
adds the `flightdeck-plugins` marketplace when Claude Code lacks it and
installs the plugin, `--server` and `--token-file` point it at another
server, `--dry-run` shows what would change and what the plugin
records, and `--remove` takes it out again. `install.sh` and
`install.ps1` offer to connect each coding agent they find right after
installing the binary, and `FLIGHTDECK_CONNECT` decides for scripted
installs. `flightdeck connect` works on Windows with `claude.exe` or
npm's `claude.cmd` shim. The release pipeline builds the tag that was
pushed when a dry-run tag sits on the same commit, and the install gate
waits out PyPI's index lag. The repository no longer ships Claude Code
agent definitions or a review hook. Plugin users update with
`claude plugin update flightdeck@flightdeck-plugins`; marketplace
installs do not update themselves.

### Added

- **`flightdeck connect` connects a coding agent in one command,
  starting with Claude Code.** `flightdeck connect claude-code` adds the
  `flightdeck-plugins` marketplace to Claude Code when it is missing and
  installs the plugin for your user; `--server <url>` saves another
  server's address in the plugin's options, with its token read from
  `--token-file` or `FLIGHTDECK_TOKEN` (no flag takes the token itself,
  so it never shows in the process list) and kept in Claude Code's
  credential store. Connecting an agent that is already connected
  changes nothing and says so (the server is compared as the sensor and
  the plugin read it, so `http://localhost:4000/` and its `/ingest` form
  are the same server); `--remove` uninstalls the plugin and its saved
  options, and needs `--yes` without a terminal. `flightdeck connect`
  alone lists the agents the binary can connect, whether each is found
  and connected, and to which server; `--dry-run` prints what connecting
  would change and what the plugin records (prompts, responses, tool
  results and sanitised tool inputs) and where it sends it. On a
  terminal the command shows the same and asks first (`--yes` skips
  that). A `flightdeck-plugins` marketplace Claude Code already has from
  another source (a local checkout, a fork) is named, and the plugin is
  installed from it only after a yes on a terminal. Exit status 0 when
  done or nothing to do, 1 when a step fails, 2 for a usage error, 3
  when the agent is not on the machine, 4 when the plan needs a yes on
  a terminal. Every `claude` command it runs has a timeout that ends
  its child processes too. On Windows it finds `claude.exe` or an npm
  `claude.cmd` shim and ends the CLI's whole process tree on a timeout;
  CI runs the connect tests there as well, through a `claude.cmd`
  batch shim, as npm installs it, that starts a stand-in `claude.exe`.
  Each agent is a connector of the same command, so the agents still
  to come plug in without changing it or the installers (D275).
- **The installers offer to connect the coding agents they find.**
  After installing the binary, `install.sh` and `install.ps1` show what
  connecting would change and what the plugin records, then ask
  `Connect Claude Code to Flightdeck? [Y/n]` for each agent found that
  is not connected yet (`install.sh` asks on the terminal even under
  `curl | sh`, and takes no answer within 60 seconds as no); without a
  terminal, or in the background, they print the command instead, and
  a plan that needs the person's own yes (a plugin from another
  marketplace) is not asked about: they say to run the command.
  `FLIGHTDECK_CONNECT=claude-code` (agent ids separated by commas,
  `all` or `none`) decides without asking, for CI and scripted installs.
  A connect that fails prints why and the command to run later, and the
  install still succeeds. The Homebrew formula's notes name the command.

### Fixed

- **The release pipeline builds the tag that was pushed.** A final tag
  goes on the commit its dry run passed on, so that commit carries both
  `vX.Y.Z` and `vX.Y.Z-rc.N`, and goreleaser took the higher-sorting
  `-rc.N`: the first v0.9.0 release run built the dry run's version and
  published nothing. The release workflow now names the pushed tag to
  goreleaser. The install gate's `uvx` step retries with `--refresh`
  for up to ten minutes while PyPI's index catches up with the upload,
  as its `pip` step already did, and the gate pins the uv version CI
  uses.

### Removed

- **The Claude Code agent definitions and review hook are no longer
  shipped in the repository.** `.claude/` (the reviewer agents and their
  guidelines, the `/audit-repo` command and the Stop hook in
  `.claude/settings.json`) is gone and gitignored: Claude Code
  configuration is per-developer. The review rubric stays in
  CONTRIBUTING.md.

## v0.9.0 — 2026-11-14

Flightdeck is one binary. `flightdeck` runs the whole control plane,
ingestion, workers, query API and dashboard, with SQLite and the
message bus inside it, and installs with one command:
`curl -fsSL https://flightdeck-hq.com/install.sh | sh`, or
`irm https://flightdeck-hq.com/install.ps1 | iex` on Windows. Docker
Compose and the Helm chart run the same single image, and Postgres is
one `--database-url` away. Claude Code, the Claude Agent SDK and agent
frameworks that emit OpenTelemetry GenAI traces report over
OpenTelemetry, the sensor wraps the OpenAI Agents SDK, and
`flightdeck_sensor.init()` needs no arguments against a local server.
Claude Code sessions can be stopped and held to token budgets. The
sensor and the plugin take one server address, a session that is not
being recorded says so, and the Prompts tab shows a long tool output as
readable text. The per-service images are no longer published.

### Added

- **One `flightdeck` binary runs the whole control plane, with nothing
  to configure.** `flightdeck` starts the ingestion API, the workers and
  the query API in one process on `127.0.0.1:4000`, with the database
  (SQLite, in `~/.flightdeck/flightdeck.db`), NATS JetStream (no port,
  store under `~/.flightdeck/nats`) and the dashboard all inside the
  binary; `/api` and `/ingest` are the two prefixes, as behind the
  compose nginx. `--database-url postgres://...` uses a Postgres
  database instead, and `sqlite:///path/to/file.db` a SQLite file
  elsewhere; anything else is refused at start with the accepted forms.
  The schema migrations of either backend run at start from the binary.
  A Postgres that is still starting is waited for up to a minute; a
  wrong password, a database that does not exist or a URL that does
  not parse ends the start at once, with the reason and without the
  password.
  The three services share one notification bus and one database: on
  SQLite every write queues on the file's single writer connection and
  each service reads through connections of its own; on Postgres each
  service keeps a pool of its own. A second `flightdeck` on the same data dir or the same
  SQLite file exits at once, naming the process that holds it. A stop
  on Ctrl+C or SIGTERM closes the database cleanly (the write-ahead log
  is folded into the file), and the next start finds every session,
  event and token. Back the SQLite file up with `sqlite3
  ~/.flightdeck/flightdeck.db "VACUUM INTO '/backup/flightdeck.db'"`.
  On loopback the development token works and is printed; on any other
  `--listen`, or with `--domain example.com` (TLS from Let's Encrypt on
  :443, :80 redirecting), an `ftd_` token is minted on the first start,
  printed once and kept in `~/.flightdeck/secrets.json` for the
  dashboard. `--nats-url` uses an external NATS instead; `--metrics`
  opens the services' metrics listeners. `make build-flightdeck` builds
  it, `go run ./cmd/flightdeck` runs it from source, and the
  dashboard's Vite proxy now points at `:4000`, so `npm run dev` in
  `dashboard/` works against the binary. Each service also exports an
  `app` package (`ingestion/app`, `workers/app`, `api/app`) the binary
  and the standalone services share.

- **`flightdeck health` and a health check in the image.** `flightdeck
  health` asks the running instance whether its query API and its
  ingestion API answer, prints one line and exits 0 or 1. It takes the
  server's `--listen` and `--domain` (or `FLIGHTDECK_LISTEN` and
  `FLIGHTDECK_DOMAIN`), needs no token and touches neither the data dir
  nor the database. A listen on every interface is probed on
  `127.0.0.1`, then on `::1`, so a container without IPv6 on its
  loopback is still found healthy. The Docker image, which has no shell or curl, runs
  it as its `HEALTHCHECK`, so `docker ps` shows the container `healthy`
  and a Compose `depends_on: condition: service_healthy` works; a
  Kubernetes exec probe runs the same command. The image now sets its
  data dir and listen address as `FLIGHTDECK_DATA_DIR=/data` and
  `FLIGHTDECK_LISTEN=:4000` in the environment instead of as flags, so
  the health check reads what the server reads.

- **The binary answers only for the names it is known by.** The
  dashboard's token is served by `/runtime-config.json` with no
  credential, so a page on another site could reach a loopback-only
  `flightdeck` through the user's browser under a name of its own (DNS
  rebinding) and read it. Every request's `Host` is now checked: an IP
  address, `localhost`, the `--domain` and the names in the new
  `--allowed-hosts` (`FLIGHTDECK_ALLOWED_HOSTS`) are answered, anything
  else gets 421 naming the refused host and the setting to add it to,
  and is logged once per host name. The check is on for a
  loopback listen, with `--domain`, whenever a list is set, and in the
  Docker image (which sets `FLIGHTDECK_ALLOWED_HOSTS=localhost`); a
  listen address beyond loopback with no list answers any name, as
  before. A container reached by a name (a Compose service name, a
  reverse proxy's host) needs that name in the list, which compose
  passes through from `docker/.env`. With the check on, the fleet
  stream also refuses a browser page of another site (403, naming the
  setting); with it off, it checks no `Origin`, so a reverse proxy that
  rewrites the `Host` to its upstream keeps the live feed.

- **The query API runs on SQLite or Postgres.** Every store of the API
  (`api/internal/store`), the token validator and the WebSocket hub go
  through the `storage` boundary: plain `database/sql` on either engine,
  the dialect helpers for what differs (JSON paths, array membership,
  case-insensitive match, percentiles, date truncation and time
  differences), and a per-backend query file where a query differs
  beyond them (the price lookup, the framework unnest, the context
  facets, row locks). Fleet and directive notifications and token
  revocations travel on the storage Bus (in-process on SQLite,
  LISTEN/NOTIFY on Postgres). SQLite connections carry `regexp_like`,
  `regexp_replace`, `percentile_cont` and `gen_random_uuid` with
  Postgres' semantics, so the SQL spells them the same on both. Every
  api database test runs on both backends, and a cross-backend
  equivalence test runs every analytics metric and dimension pair, the
  session, event, agent and search queries over one fixture and
  compares the results to one golden. Search results now carry their
  timestamps as RFC 3339 UTC strings on both backends.
- `GET /v1/sessions` orders a NULL sort key last in either direction
  (`sort=model&order=desc` put sessions without a model first on
  Postgres before).
- `GET /v1/agents?search=` matches `%`, `_` and `\` literally, as the
  other search inputs do.
- `GET /v1/analytics?granularity=hour` buckets by hour (`date` is
  `YYYY-MM-DDTHH:00Z`); it grouped by calendar day before.

- **The dashboard token can be supplied.** Outside loopback the binary
  minted its dashboard token on the first start, so nobody could know it
  beforehand and every instance on one Postgres database minted its own.
  `FLIGHTDECK_DASHBOARD_TOKEN_FILE` now names a file that holds the
  token (a mounted Kubernetes or Docker secret) and
  `FLIGHTDECK_DASHBOARD_TOKEN` holds it directly; the file is preferred
  and wins when both are set, since a variable is visible to anything
  that can read the process's environment (`/proc/<pid>/environ`,
  `docker inspect`, child processes). The value must look like a
  minted token (`printf 'ftd_%s' "$(openssl rand -hex 16)"`) and not
  typed (a repeated half or a run of consecutive digits is refused);
  it is refused otherwise without being repeated. It is stored once,
  as an access token named after its prefix (`Supplied dashboard token
  (ftd_a07a)`), however many instances start with it; the start-up
  block prints where it came from, never the token. A token supplied
  earlier stays valid until it is revoked, so that old pods of a
  rolling update keep working. To rotate, supply the new token, restart
  every instance, then revoke the old row in Settings; a row revoked
  while its token is still supplied comes back at the next start.
  `/runtime-config.json` serves it to the dashboard as it serves a
  minted one, so use a value that protects nothing else.

- **`flightdeck_sensor.init()` needs no arguments against a local
  stack.** `server` and `token` are optional: each resolves as the kwarg,
  else `FLIGHTDECK_SERVER` / `FLIGHTDECK_TOKEN`, else the default
  (`http://localhost:4000/ingest` and the dev token `tok_dev`). The token
  default applies only when the server was defaulted too and its host is
  loopback, and `init()` logs one warning when it is in use; a server
  given without a token raises `ConfigurationError` (now a `ValueError`)
  naming both variables, so the dev token is never sent to a server the
  caller chose. The quickstart is `pip install flightdeck-sensor`, then
  `init(); patch()` (D264).
- **Flightdeck installs with one command.** Each release ships the
  `flightdeck` binary for Linux, macOS and Windows on amd64 and arm64:
  `curl -fsSL https://flightdeck-hq.com/install.sh | sh`
  (or `irm https://flightdeck-hq.com/install.ps1 | iex` on Windows)
  downloads the archive for
  the machine, verifies it against the release's `checksums.txt` and
  installs it without sudo; `brew install flightdeckhq/tap/flightdeck`
  installs it from the new Homebrew tap, where `brew services start
  flightdeck` keeps it running on the same `~/.flightdeck` a `flightdeck`
  run by hand uses; `pip install flightdeck-cli` (or `uvx
  flightdeck-cli`, `pipx run flightdeck-cli`) installs the same binary
  from PyPI with a `flightdeck` command; and `docker run -p
  127.0.0.1:4000:4000 -v flightdeck:/data flightdeckhq/flightdeck`
  runs the new all-in-one image (distroless, non-root, amd64 and arm64),
  whose first start prints the dashboard token in its start-up block
  (`docker logs` when detached) and which keeps its SQLite database in
  the volume. None of them needs a database or any other setting. A
  data dir the binary may not write to (a host directory of another
  user bind-mounted into the container) stops the start with an error
  naming the directory, the user id and the fix.
  `flightdeck --version` prints the release the binary came from, and
  the release's `checksums.txt` is signed with Sigstore: both installers
  verify the signature when `cosign` is installed. The installers are
  served from the project's site as copies of the repository's
  (`docs/install.sh`, `docs/install.ps1`, which CI keeps identical to
  the root files); the repository's raw address serves the same scripts
  and is the fallback (D269). The Windows installer runs under Windows
  PowerShell 5.1 as well as PowerShell 7, appends its directory to the
  user PATH without expanding the `%VARIABLES%` in it or changing its
  registry type, and leaves no variable or preference of its own in
  the session that ran it. It refuses a `VERSION` that is not a release
  tag, never takes the PATH past the 32,767 characters Windows allows,
  and does not add a directory the PATH already has in quotes. CI runs
  it on Windows under both shells on every pull request.

- **The sensor wraps the OpenAI Agents SDK.** With `openai-agents` 0.6 or
  later (`pip install flightdeck-sensor[openai-agents]`), `patch()` opens
  a child session for each agent that runs and for each agent used as a
  tool (nested under the agent that called it), reports hand-offs as
  `agent_handoff` and a guardrail that fires as the new
  `guardrail_tripwire` signal (names only; the dashboard reads
  `guardrail tripped · <guardrail> · <kind>`), and stores the run's
  conversation id in the child's context as `gen_ai_conversation_id`.
  Model, tool and MCP calls stay on the sensor's session, so a Stop or a
  token budget applies to the whole run; a Stop also halts the run when
  the next agent starts or hands off. The sensor warns once when the
  OpenTelemetry instrumentation may report the same run a second time
  (D259).

- **Claude Code reports to Flightdeck over OpenTelemetry.** Point Claude
  Code's telemetry at the ingestion API (`CLAUDE_CODE_ENABLE_TELEMETRY=1`,
  `OTEL_LOGS_EXPORTER=otlp`, `OTEL_EXPORTER_OTLP_ENDPOINT=https://<host>/ingest`,
  `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <token>"`) and runs no
  hook sees, such as `claude --bare`, CI and cloud sessions, show up as
  `claude_code` sessions: prompts, model calls with tokens, TTFT and
  Claude Code's own cost, tool calls (MCP ones by server and tool), denied
  tools, API errors and sub-agents as child sessions (a sub-agent resumed
  with `SendMessage` re-attaches its child session, and the resumed run's
  tokens count toward it). They observe only,
  with no Stop button. Billing defaults to subscription
  (`flightdeck.billing_mode` overrides it) and content stays off unless
  the exporter sets `OTEL_RESOURCE_ATTRIBUTES=flightdeck.capture_prompts=true`.
  A session the plugin or the Agent SDK already reports is not reported a
  second time.
- **The dashboard shows where a Claude Code session comes from.** A
  session reported over OpenTelemetry carries an `OTEL` pill beside its
  `CLAUDE CODE` pill on the Fleet rows, the Agents table, the agent
  drawer and the search palette, and its run drawer reads "Claude Code
  … via OpenTelemetry" (or "via plugin") with the Claude Code version.
  Such a session offers no Stop and no custom-directive triggers. The
  agent rows of `GET /v1/fleet`, `GET /v1/agents` and the agent hits of
  `GET /v1/search` carry the latest session's `telemetry`.
- **The README shows how to send Claude Code's OpenTelemetry to
  Flightdeck.** It covers the environment to set and what each variable
  does, what such a session shows, what a repository's own settings can
  change, and how to roll it out through managed settings, GitHub
  Actions, cloud sessions and the TypeScript Agent SDK. The plugin README
  points `claude --bare` runs at it, and says which `FLIGHTDECK_*`
  settings a repository can set for its own sessions.
- **Claude Code sessions can be stopped and held to token budgets.** With
  the plugin option `enforcement` on (or `FLIGHTDECK_ENFORCEMENT=1`), the
  dashboard's Stop button and token policies reach Claude Code: a stop or
  a budget block denies the next tool call and blocks later prompts, and
  a warn or degrade threshold shows the developer a message. Off by
  default; with it off the gate costs a few milliseconds per tool call.
- **A directive can address every live run of an agent.**
  `POST /v1/directives` accepts `agent_id` for `shutdown` and `custom`:
  the API sends one directive to each active or idle run of the agent
  that can act on it (for `custom`, a run whose flavor registered the
  directive; an optional `flavor` narrows it), in one transaction. Every
  201 carries `X-Directive-Count`, how many runs the request reached.
- **A model call shows the reasoning effort it ran at.** The event
  drawer lists Effort (Claude Code's `low` to `max`) beside the serving
  details. Claude Code calls also record their API request id and the
  conversation's running token total.
- **An idle agent-team teammate shows on the Claude Code timeline** as a
  `session_signal` naming the teammate.
- **Claude Agent SDK runs are observed.** After `flightdeck_sensor.patch()`,
  each `query()` call or `ClaudeSDKClient` connection lands as its own
  `claude_agent_sdk` session with its model calls, token counts (cache
  split included), tool calls and billing mode. Install with
  `pip install flightdeck-sensor[claude-agent-sdk]`. A Claude Code plugin
  loaded into the run stays silent so the run is counted once; plugin
  releases before this one report it a second time as a `claude_code`
  session.
- **Claude Agent SDK runs can be stopped and are held to the MCP
  policy.** The dashboard's Stop button, fleet-wide stops and token
  budgets reach an SDK run: a stop denies its next tool call and blocks
  later prompts, and budget warnings reach the run as a message. Its MCP
  tool calls are checked against the flavor's MCP Protection Policy.
- **CI scans the npm and pip dependencies for known vulnerabilities**,
  alongside `govulncheck` for Go and Trivy for the release images. The
  new `Dependency vulnerability scan (npm, pip)` job fails on a high or
  critical advisory in any dashboard dependency (dev ones build the
  shipped bundle), in a plugin production dependency, and on any
  advisory in the sensor's core runtime dependencies. A plugin
  dependency added without a `package-lock.json` fails it too. Lower npm
  severities and the sensor's extras are reported without failing.
  Excused advisories live in `.github/vuln-ignore.toml`, each with a
  reason and an expiry date. Run it locally with `make vuln-scan`.
  `simple-icons` moves to the dashboard's `dependencies`, since the
  bundle imports it.
- **The staging tables for OpenTelemetry GenAI traces.** Migration
  000035 adds `otlp_traces`, `otlp_spans` and `otlp_span_content`, and
  the ingestion API gains the store that stages a trace's records,
  leases due traces to one replica at a time, marks what an assembly
  published and sweeps finished traces and old content. The receiver
  writes to them for the agent frameworks below
  ([#184](https://github.com/flightdeckhq/flightdeck/issues/184)).
  Migration 000036 adds `otlp_spans.assembled_in`, the assembly that
  marked each record, so an agent already published keeps its parent
  however late an ancestor of it arrives.
- **Agent frameworks report to Flightdeck over OpenTelemetry.** Point a
  Pydantic AI, Strands Agents, OpenAI Agents SDK or Google ADK app's
  OTLP exporter at the ingestion API (`/ingest/v1/traces`, and
  `/ingest/v1/logs` for Google ADK) with a Flightdeck token, and each
  run shows up a few seconds after it ends, already closed, with its
  real start and end times. Each named agent is a session (an agent
  called as a tool is a child session, at any depth; agents that hand
  off are sibling sessions with an `agent_handoff` signal), with its
  model calls, tokens from the outermost call only, failed calls and
  tool calls. Sessions are `client_type=otlp`, observe only, and name
  the framework in `context.frameworks`. Set
  `OTEL_RESOURCE_ATTRIBUTES=flightdeck.flavor=<app>,flightdeck.agent_type=coding`
  to name the app and agent type (the default is `production`).
  Metrics are counted as rejected, since they repeat the spans' usage,
  and a scope the receiver does not map is rejected with its name
  ([#252](https://github.com/flightdeckhq/flightdeck/pull/252)).
- **Prompt capture for those frameworks.** With
  `flightdeck.capture_prompts=true` in `OTEL_RESOURCE_ATTRIBUTES` (and
  the framework's own content capture on), each model call's messages,
  response, system instructions and tool definitions, each tool's
  arguments and result, a failed tool's or agent's error text and a
  child agent's incoming and outgoing messages are stored as the
  framework sent them, under `provider=otel_genai`, and served by
  `GET /v1/events/{id}/content`. Google ADK's content arrives on its log
  records and is joined to its calls whichever arrives first. Content
  waits in a staging table until its trace is assembled. Without
  capture, nothing of it is staged or stored. `[REDACTED]` now counts
  as no content, as `<REDACTED>` does
  ([#253](https://github.com/flightdeckhq/flightdeck/pull/253)).
- **The dashboard shows those frameworks' runs.** The run drawer names
  the framework and its version ("Pydantic AI v2.64.0 via
  OpenTelemetry"), shows the run's trace id and marks a trace's
  unattributed session; the OTel pill on the Agents table and the agent
  drawer names the framework too. The Prompts tab shows each call's
  system instructions, messages, response and tool definitions, and
  each tool call's arguments and result, as the framework sent them:
  GenAI message parts, Strands' content blocks, OpenAI Agents' text, in
  both themes, with Raw for the stored value. A hand-off reads
  "hand-off · triage_agent → weather_agent" in the run's timeline.
- **A playground script per OpenTelemetry framework.**
  `playground/32_genai_pydantic_ai.py` through `35_genai_google_adk.py`
  point each framework's OTLP exporter at a Flightdeck stack, run an
  agent that calls a sub-agent as a tool, and check the two sessions
  that come back: the parent and child, tokens, tool calls and stored
  content (`make playground-genai-<framework>`).
- **The Prompts tab no longer says capture is off when it is on.**
  `GET /v1/sessions/:id` returns `capture_prompts`, the session's stored
  capture posture (`true`, `false`, or `null` before a `session_start`
  declared it). A capture-on run that stored no content (a framework
  with its own content switch off) now reads "No content was recorded
  for this run", and an event without content in a capture-on run "No
  content was recorded for this event", each with why for an
  OpenTelemetry GenAI run, while a capture-off run keeps "Prompt capture
  is not enabled for this deployment". The run drawer's Duration of an
  ended run is now its length, not its age.
- **An agent's Fleet row splits into lanes while its runs overlap.**
  When a Claude Code coordinator fans out several sub-agents of one
  role, their runs used to stack their circles on one line. While two or
  more of an agent's runs overlap in the window, its row (still one row,
  48 px tall) now splits into up to four lanes: each run's circles,
  ▶ and ■ sit on its own lane, a line joins them, and a sub-agent
  connector ends on its run's lane. A fifth run onwards shares the
  fourth lane, whose marks say how many runs share it. Circles shrink
  with the lane count (22, 18, 12, then 10 px without an icon). A stale
  run's line is dashed from its last signal. A run line opens its run
  like a glyph, and takes keyboard focus when the run's glyphs are out
  of view. The row is one line again once the overlap leaves the window
  ([#256](https://github.com/flightdeckhq/flightdeck/pull/256)).
- **The ingestion and query APIs report request latency.** Each serves a
  Prometheus histogram, `flightdeck_http_request_duration_seconds`,
  labelled by route pattern (`/v1/agents/{agent_id}/summary`, never a
  raw path; `unmatched` for a 404 or 405), method and status class, at
  `GET /metrics` on a listener of its own: port 9103 on ingestion and
  9104 on the query API, set with `FLIGHTDECK_METRICS_PORT` (`0` turns
  it off). The listener carries no auth, so compose does not publish it
  and nginx does not route to it; the Helm chart declares it on the pods
  and lists it on headless `<release>-ingestion-metrics` and
  `<release>-api-metrics` Services for scrapers
  ([#178](https://github.com/flightdeckhq/flightdeck/issues/178)).
- **Compose rotates every service's logs.** Each container logs through
  `json-file` with a 20 MiB file size and five files kept, at most
  100 MiB per container, so a flood of dropped events no longer grows
  the workers' log until the host disk is full
  ([#178](https://github.com/flightdeckhq/flightdeck/issues/178)).
- **The sensor can report an agent hand-off.** `Session.emit_agent_handoff`
  sends the `agent_handoff` signal the OpenTelemetry GenAI receiver
  already records, on the session of the agent handing off (the sensor's
  own or a child session), with the two agents' names and no content, so
  a hand-off from a native framework wrap and one from an exporter read
  the same on the dashboard. The Google ADK and OpenAI Agents SDK wraps
  to come report through it
  ([#185](https://github.com/flightdeckhq/flightdeck/issues/185)).
- **LlamaIndex agent workflows open a child session per agent.** With
  `patch()`, each agent of a `FunctionAgent`, `ReActAgent`,
  `CodeActAgent` or `AgentWorkflow` run (llama-index-core 0.14+) is a
  child session named after the agent, and a multi-agent hand-off ends
  one child, opens the next and records an `agent_handoff` signal. As
  for CrewAI and LangGraph, the agents' model, tool and MCP calls stay
  on the sensor's session, whose budget and Stop act on the whole run.
  Tool calls ReActAgent parses from the model's text are reported too,
  and a tool call is never reported twice
  ([#185](https://github.com/flightdeckhq/flightdeck/issues/185)).

### Fixed

- **One `FLIGHTDECK_SERVER` value works for the sensor and the Claude
  Code plugin.** The `flightdeck` start-up block prints its ingestion
  URL (`http://localhost:4000/ingest`) as the value for both, but the
  plugin appended `/ingest/v1/events` to it, posted to
  `/ingest/ingest/v1/events`, got a 404 and recorded nothing. The plugin
  now takes the base URL or the ingestion URL, with or without a
  trailing slash, and so does a reverse proxy's prefix
  (`https://example.com/fd`, `https://example.com/fd/ingest`). A base
  URL with a trailing slash also failed before. The sensor accepted
  both forms already; it now looks only at the URL's path, so a control
  plane at `https://ingest.example.com` gets `/ingest` appended and its
  API calls stay on that host (they went to `https://api.example.com`,
  with the access token). The sensor, the plugin and the playground
  apply one rule: a path whose last segment is `ingest` is the
  ingestion URL, any other path (`/ingestion`, `/ingest-eu`) is the
  base. Credentials in the server URL are dropped, with a warning, by
  both, and neither the plugin's notice nor its log lines show them.
  They are read from the URL's authority only: the plugin took an `@`
  in the query or the fragment for the end of the credentials, so
  `https://good.example#@evil.example` sent events, with the access
  token, to `evil.example`.
- **A cut tool input says it was cut.** The plugin keeps a tool's
  `command`, `query` and `pattern` to 200 characters and a sub-agent's
  `prompt` to 100, and cut them with no sign, so the session drawer
  showed a command that stopped mid-way as if it were the whole command.
  A cut value now ends with `…` and the event's `tool_use` block lists
  it in `truncated`, beside the input, as a JSON Pointer
  (`"truncated": ["/command"]`, D272); the bounds are unchanged. The
  bounds count characters, so a cut no longer splits one in two.
- **A long tool output reads as text in the Prompts tab.** The plugin
  kept the first 2000 characters of a tool's response by cutting its
  JSON text mid-way, so every Bash result over that showed in Pretty as
  one line of escaped JSON (`{"stdout":"--- PASS: …\n=== RUN …`) while
  Raw read better. The bound stays, but the plugin now cuts inside the
  response: the long strings (stdout, a file's content) and lists are
  shortened to one common length so the whole fits, and the stored
  output stays valid JSON. Nothing is added inside the response: a cut
  string ends with `…`, and the `tool_result` block names each cut
  value beside its content, `"truncated": ["/stdout"]` (JSON Pointers),
  so a tool's own fields, Glob's `truncated` flag among them, stay as
  the tool sent them. A string response is cut as text, named `[""]`.
  In the session drawer, Pretty shows a result's stdout and stderr as
  terminal text with their line breaks (stderr set apart, a long block
  scrolling), text that holds JSON pretty-printed as before, its other
  fields compactly, and which values were cut and how much each kept.
  Results stored by earlier plugin versions, JSON text cut mid-way, are
  read up to the cut and shown the same way, with a note saying where
  the stored text ends; a provider's tool result is never read so. A
  tool input whose block names cut fields shows how many characters
  each kept. Raw still shows the stored block (D274).
- **A Claude Code session that is not being recorded says so.** When
  the server does not accept a session's first event (no answer, an
  address that is not a Flightdeck server's, a refused token), the
  `SessionStart` hook shows a warning in Claude Code, once per session,
  naming what happened and the setting to change; the token is never
  printed. Before, the only trace was a line in Claude Code's debug
  log. The hook still exits 0 and the session carries on. A first event
  the server does not answer within two seconds (a cold server's first
  event can take longer) is sent once more before any warning, so a
  session that is being recorded is not reported as lost. Every send of
  a session's `session_start`, the second attempt and a later hook's
  backstop alike, is the same event, with the same id and time, so a
  server that stored one and answered it late keeps one; a sub-agent's
  child `session_start` too.
- **A resent `session_start` no longer marks its session re-attached.**
  Ingestion attached every arrival of a `session_start`, so a copy sent
  again after a slow answer (the Claude Code plugin's retry, an
  OpenTelemetry exporter's retried batch) recorded an attachment, which
  the dashboard draws as a re-attached run, and moved the session's
  start sequence. The event id is now the key: a start is attached and
  stamped once per id, and a copy gets the first copy's answer (D273;
  migration 000037 adds `session_start_receipts`).
- **Instances that start together on one database all come up.** Two
  `flightdeck` binaries (or several workers' replicas) started at once
  on an empty Postgres database deadlocked in migration 30, whose index
  is built `CONCURRENTLY`: the instance waiting for golang-migrate's
  lock held a transaction the index build waited for. Postgres cancelled
  the build, and the schema was left dirty at version 30, so neither
  instance started again. The storage module now takes a lock of its own
  before golang-migrate does, asked for in statements that return at
  once, so the others wait without holding anything; they then find the
  schema current. On SQLite a lock file beside the database
  (`flightdeck.db.migrate.lock`) does the same for several processes,
  which before failed with `database is locked`. A waiting instance logs
  that it waits and gives up after ten minutes. A schema an interrupted
  migration left dirty is refused with the version, its file and the
  steps to recover, and is never forced.
- **Analytics no longer fail on a read-only root filesystem.** With
  `docker run --read-only` (or `readOnlyRootFilesystem: true`) SQLite
  had no directory for its temporary files, which it needs once a sort
  or a `GROUP BY` outgrows its cache: on a database of 300,000 events
  the analytics requests answered 500 (`disk I/O error (6410)`) and the
  pricing table's sync at start failed. The binary now keeps SQLite's
  temporary files in `<data dir>/tmp` (mode 0700, emptied at every
  start of the files SQLite left there, and of nothing else), on disk
  and on the volume that holds the database, so everything it writes is
  under the data dir. A symbolic link or a file in place of `tmp` is
  replaced, never followed.
- **The start-up block of a container shows an address a person can
  use.** For a listen on every interface (`:4000`, the image's) the
  block printed `http://<host name>:4000`, and a container's host name
  is its id. It now prints `http://<this-host>:4000` with a note to put
  the machine's name or address in its place; a loopback listen still
  reads `http://localhost:4000`, an address on one interface is shown
  as given, and `--domain` shows `https://<domain>`.
- **Tokens were counted twice when a worker stopped under load.** A
  stop (SIGINT, SIGTERM, `docker compose restart workers`) cancelled
  the message each worker lane was processing; one cancelled after the
  session's counters were written and before its event row was stored
  was redelivered and counted again, so a session could show more
  tokens than its events add up to. A stopping worker now finishes the
  message in flight (D265). A worker that is killed can still
  over-count by one call per lane; ARCHITECTURE states the limit.

- **A failed sub-agent's error text stays out of its session with
  capture off.** The CrewAI, LangGraph and LlamaIndex wraps sent the
  exception's message on a failed child's `session_end` whatever
  `capture_prompts` said, and an exception's text can quote a tool's
  arguments or a model's reply. The child's error block now carries the
  exception's type alone unless capture is on; the OpenAI Agents SDK
  wrap does the same.
- **A framework imported after `init()` labels its session.** `patch()`
  imports no SDK, so an application that imports its framework after
  `init()` reported `framework=null` on every event and on its session.
  The sensor now runs its framework classifiers again while the
  framework is unknown, when it builds an event and more modules are
  loaded than at the last run (never again once a label is found), and
  the worker fills a session's empty `framework` from the next call and
  adds the label to `context.frameworks`. Sessions recorded before the
  upgrade are not backfilled.
- **Analytics accepts `framework` as the second `group_by` axis.**
  `GET /v1/analytics?group_by=model,framework` (any dimension, then
  `framework`) failed with a 500; it now returns the per-framework
  breakdown.
- **Claude Agent SDK runs carry the bare `claude_agent_sdk` framework
  label.** The interceptor sent `claude-agent-sdk/<version>` as the
  per-event `framework`; it now sends `claude_agent_sdk`, with
  `claude_agent_sdk/<version>` first in the run's `context.frameworks`,
  so the analytics `framework` dimension counts Agent SDK runs. Rows
  recorded before the upgrade keep the old value; they are not
  backfilled.
- **The sensor reads every Anthropic usage breakdown on anthropic 0.x.**
  An SDK release that does not declare a usage field, such as
  `output_tokens_details` on 0.91, keeps it as a plain dict, which the
  sensor did not read, so calls with extended thinking landed without
  `tokens_reasoning`. The sensor now reads the thinking tokens, the
  one-hour cache writes and the server-tool counters in either shape. On
  the same releases, a `messages.stream()` helper passed the SDK's
  backward-compatible `isinstance` check for a raw stream, so the sensor
  gave it a raw-stream accumulator and raised a `DeprecationWarning` in
  the caller's process; it now tests the stream's class instead. A new CI
  lane runs the sensor's unit suite against the oldest anthropic, litellm
  and mcp releases the extras admit.
- **Session and event listings no longer drop rows dated ahead of the
  API's clock.** Without a `to` parameter, `GET /v1/sessions` and
  `GET /v1/events` ended the range at the API's own clock, but Postgres
  stamps a session's `started_at` and the client stamps an event's
  `occurred_at`. Whenever the API's clock read behind, a session that had
  just started or an event that had just arrived was left out of the
  listing. A dev box whose clock is stepped back about two seconds every
  few minutes emptied the state-sort integration test's listing this
  way. An omitted `to` now leaves the range without an upper bound
  (D254).
- **The sensor meters MCP calls when an LLM tool call is what first
  imports `mcp`.** With prompt capture on, the first tool call an
  Anthropic, OpenAI or litellm response carried imported the sensor's MCP
  interceptor to build the call's captured arguments, and with it the
  `mcp` SDK. `mcp` then finished importing before the interceptor had
  defined its patch, so patching it failed ("patching mcp failed; its
  calls are not metered") and every MCP call after it went unmetered. The
  captured-arguments envelope no longer lives in the MCP interceptor, so
  an LLM tool call imports no SDK, and an SDK whose first import happens
  inside the interceptor module that patches it (anthropic, openai,
  litellm and mcp alike) is now patched once that module's import ends.

- **A failed Claude Code tool call counts as an error.** The plugin and
  Claude Code's OpenTelemetry store a failed tool call as a `tool_call`
  with an `error` block. It now counts in the session listing's
  `error_types[]` and its `error_type` filter, in the agent summary's
  `errors` (and the Agents table's live count), and as one of the error
  kinds the agent drawer's Runs-tab errors column counts for a run (the
  column shows a run's distinct error kinds, not its failures). In the
  run drawer the failed row carries the red error indicator, reads
  `<tool> · failed`, and lists the error's type, class and message when
  expanded. A failed MCP call keeps its own `mcp_error_types[]`
  indicator. The `/v1/events` `mcp_server`
  facet reads a plugin-bundled server's `plugin_<plugin>_<server>` key,
  stored by plugin releases before v0.6.0, as `plugin:<plugin>:<server>`,
  so one server is one value, and filtering on the colon key matches both
  ([#179](https://github.com/flightdeckhq/flightdeck/issues/179)).

- **The sensor meters OpenAI calls on openai releases before 1.78.**
  Their client builds `chat`, `embeddings` and `responses` in its
  constructor, which the class patch never reached, so `patch()` left
  every call on those releases unmetered. The patch now installs a hook
  for each resource such a client builds, and a client built before
  `patch()` is metered from its next call. The `openai` extra's floor
  rises from 1.0 to 1.26, the first release whose chat `create` takes the
  `stream_options` the sensor adds to streamed calls; an older openai is
  left unpatched, with a warning at import, instead of having its
  streamed calls fail. A new CI lane runs the OpenAI tests against openai
  1.26.0 (D250,
  [#227](https://github.com/flightdeckhq/flightdeck/issues/227)).
- **The worker refuses a malformed `session_id` and keeps its log lines
  small.** Anything that can publish to NATS reaches the worker without
  passing ingestion's validator. An event whose `session_id` is not a
  canonical UUID is now dropped on its first delivery, counted as
  `dropped_events_total{reason="invalid_session_id"}` and logged once,
  instead of failing its database write three times. Ids, names,
  timestamps and error text the worker logs are capped (64 bytes for an
  id, 1 KiB for an error), so a megabyte field no longer makes a
  megabyte log line
  ([#180](https://github.com/flightdeckhq/flightdeck/issues/180)).
- **The Prompts tab shows a tool call's captured arguments and
  result.** A sensor `tool_call`, an `mcp_tool_call` or `mcp_prompt_get`
  and a Claude Code `tool_call` reported over OpenTelemetry keep their
  captured arguments and result in `event_content`'s `tool_input` and
  `tool_output`, which the Prompts tab never read: it showed the `{}`
  such a row stores as its response. It now shows the arguments and
  the result, each with its Pretty / Raw toggle, and no `{}` response.
  The run drawer's Prompts tab now lists MCP tool calls and prompt
  fetches that stored content, and the header no longer ends in a stray
  `·` when the content names no model. An MCP call's details on the
  Details tab show the arguments and result it stored instead of
  claiming capture is off, and a call of a capture-on run that recorded
  nothing says so. The Claude Code plugin's hook tool calls render as
  before ([#260](https://github.com/flightdeckhq/flightdeck/pull/260)).
- **The Prompts tab shows an OpenAI Responses call's input.** A
  Responses call (the OpenAI SDK's or litellm's) stores its request as
  `instructions` and `input`, with no `messages`, so the Prompts tab
  showed no request at all. It now shows the input in the Responses
  API's terms: a string as written, or one box per input item (a message
  with its role and content parts, a `function_call` with its arguments,
  a `function_call_output` with its result, a `reasoning` summary, and
  any other item labelled by its type with its JSON). The system text
  is labelled `instructions`, not System, and a Responses function
  tool shows its parameters. A litellm `text_completion` call shows its
  prompt under Prompt (D252,
  [#222](https://github.com/flightdeckhq/flightdeck/issues/222)).
- **A litellm Responses stream left early stores a Responses
  response.** With capture on, a `litellm.responses(stream=True)` or
  `aresponses(stream=True)` call the caller left before its terminal
  event stored a response with no `object`, so the Prompts tab labelled
  its `instructions` as System and showed no Input. The sensor now
  keeps the response the `response.created` / `response.in_progress`
  events carry and stores it (`object: "response"`,
  `status: "in_progress"`, no output) when no terminal event arrived,
  as an OpenAI SDK Responses stream already did. Usage, model and stop
  reason still come from the streamed events
  ([#268](https://github.com/flightdeckhq/flightdeck/pull/268)).
- **The Fleet swimlane's newest events are no longer cut off.** The
  time scale now leaves half a circle plus a small buffer at both ends
  of the timeline, shared by the rows, the grid lines and the time
  axis. A circle at "now" shows whole instead of being clipped at the
  panel's edge (at 1h the newest half minute was hidden and the two
  minutes before it cut off), every circle
  sits on its time's grid line rather than 19 px to its right, and the
  ▶ of a run that has just started sits at its start. The now line
  moves 19 px left and the axis is about 4% narrower
  ([#257](https://github.com/flightdeckhq/flightdeck/pull/257)).
- **A U+0000 in an event no longer fails it.** Postgres cannot store
  U+0000 (sent as `\u0000` in JSON) or an unpaired UTF-16
  surrogate escape, so one in an event's fields (a name, a sub-agent
  message, an error) made the worker fail the event on every
  redelivery, one in its captured content made the worker store the
  event without that content, and one in an OpenTelemetry GenAI export
  failed it on every retry. Ingestion now replaces each with
  U+FFFD in events it receives or builds and in records it
  stages ([#253](https://github.com/flightdeckhq/flightdeck/pull/253)).
- **Captured content survives several worker replicas.** The workers
  share one NATS consumer (the Helm chart runs two), so one replica
  could store a call's content before another had stored its session's
  `session_start`, and the content was dropped as if capture were off.
  A call carrying content now waits for its session's capture posture,
  redelivered after one second and after two, before the worker falls
  back. A late call of a session assembled from OpenTelemetry GenAI
  spans waits the same way for its re-attaching `session_start`, so its
  tokens count; every other call that reaches a closed session is
  skipped at once, as before.
- **Tokens of a stream that failed midway count in the server totals.**
  The provider bills the tokens a stream delivered before it failed, and
  the sensor reports them on the `llm_error`
  (`error.partial_tokens_input` / `partial_tokens_output`), but only its
  local budget counted them. The worker now stores them as the
  `llm_error`'s token counts, so they reach the session's and the agent's
  token totals, the analytics `tokens`, `estimated_cost`,
  `parent_token_sum` and `child_token_sum` metrics, the per-agent summary
  and the dashboard's token totals. The sensor stamps the call's billing
  mode on such an `llm_error` (a `local` or `subscription` call stays out
  of the cost; an error from an older sensor is billed as its session's
  calls are), and the tokens are priced at the model's input and output
  rates. Errors stored before this release are not recounted
  ([#172](https://github.com/flightdeckhq/flightdeck/issues/172)).
- **The Agents table's token, error and latency cells update live.**
  The live patch looked up an event's agent by the event's flavor, a
  label that never equals an agent id, so the cells changed only when
  the page fetched the summaries again. It now takes the agent from the
  session the live stream sends with the event, or from the fleet row
  that holds the event's run.
- **Fleet swimlane circles sit on their row's centre line.** Circles
  were shifted up twice (a CSS translate and an inline transform), so
  they sat about 11 px high on every row, crowded the top-edge run
  glyphs, and lost their top to the expanded ALL row's clip. They are
  now centred on their row and on their time's x, the ALL row lines up
  with the agent rows, and run glyphs line up with the circles of the
  same instant (they move 11 px right).
- **A sub-agent row keeps its role readable.** At the default 460 px
  label column, a sub-agent's name (`user@host/role`) shrank to its
  48 px floor and read `omria…` on every child row. The name now gives
  way at its head and keeps the `/role` suffix whole, and the row's
  `↳ parent` pill shrinks first.
- **Sub-agent connectors end on the circles they join**, instead of
  19 px left of and about 11 px below them, and hovering a run's
  circle or glyph lights that run's connectors.
- **A sub-agent row's label hides the circles scrolled under it.** When
  the swimlane scrolled sideways (a narrow window, the per-agent
  swimlane modal), older circles showed through a child row's
  translucent label, over its pills and status badge. The label now
  paints the same look opaquely, and while the swimlane is scrolled
  sideways it keeps its 2 px accent line pinned at its left edge.
- **Fleet run glyphs mark where each run really started and ended.**
  On a row with several runs, the ▶ and ■ glyphs now:
  - take the top edge whenever no other run overlaps them in the
    window, and share the bottom edge only while one does. A freed top
    edge used to stay unused, and a lost run from the day before held
    it, pushing every later run's glyphs to the bottom;
  - sit side by side instead of on top of each other when runs start
    together, hand off (■▶) or are very short (▶■), so every glyph can
    be hovered and clicked;
  - show a run's end even when its start is before the window;
  - end a lost run, or one the orphan-timeout reaper closed, at its
    last signal with a hollow square, instead of reading as running
    (or as ending at the reap);
  - draw a run that ended and was resumed as segments with gaps, each
    segment with its own ▶ and ■, so another run in a gap no longer
    splits the row;
  - stay inside the panel at its right edge, so a run that has just
    started shows its ▶.
- **Fleet loads each window newest first and keeps what it already
  shows.** A busy window used to load its oldest 500 events, so its
  newest circles, and the newest entries of the live feed and the Policy
  Events and Directive Activity panels, could be missing. Fleet now
  loads the window newest first, 1,000 events a page up to 5,000.
  Switching ranges only adds circles; it used to replace a run's
  circles with the new window's, losing the newest ones. History that
  loads after live events no longer pushes them out of the live feed,
  and changing the run drawer's page size no longer clears that run's
  circles from the swimlane.
- **A run glyph in the per-agent swimlane modal opens the run drawer.**
  It used to do nothing; the event drawer's "View entire run" now works
  there too. Esc closes the event drawer, then the run drawer, then the
  modal.
- **A run re-attached by late OpenTelemetry records shows its ATTACH
  badge.** The assembler dates the re-attaching start by the records,
  minutes before ingestion records the attach, so the run drawer and
  the swimlane did not match the two and showed a plain START.
- **SIGTERM ends a process that runs the sensor, and a signal can no
  longer hang it.** The sensor's SIGTERM / SIGINT handler ended the
  session on the thread the signal interrupted, so a signal that landed
  while that thread held one of the sensor's locks deadlocked the process,
  and a SIGTERM with no handler of the application's own was swallowed:
  the process kept running with its session closed. The session now ends
  on the event queue's background thread, which sends `session_end` while
  the handler waits up to 2 seconds, and the signal is then passed on:
  SIGTERM ends the process, SIGINT raises `KeyboardInterrupt`, and an
  application's own handler is called. A SIGTERM with no handler of the
  application's own is held back until `session_end` is sent: 8 seconds
  at most, or about 10.5 when an event was being posted as the signal
  arrived (that post runs to its 10-second timeout, without a retry),
  whether the control plane is slow or down or the interrupted code still
  holds a lock. A slow DNS lookup for the control plane is not covered. A
  second signal forces the exit, and a SIGTERM the application ignores
  stays ignored
  ([#175](https://github.com/flightdeckhq/flightdeck/issues/175)).
- **Fleet shows a run going stale, lost or closed without a reload.**
  The worker marks a silent run stale after 2 minutes and lost after 30,
  and closes a lost run after `FLIGHTDECK_ORPHAN_TIMEOUT_HOURS`, but none
  of these changes reached an open dashboard, so a run that died while
  Fleet was open stayed active until the page was reloaded. Each change
  now reaches the page over the live stream, and a parent run revived by
  its sub-agent's activity shows active again. The Agents table's status
  badge follows the agent's state as the API counts it over all its
  runs, so it drops from active when the agent's last live run goes
  stale, lost or closed, including a run that ended normally, and such a
  change no longer floats the agent up the Fleet as if it were new
  activity. An open run drawer's state badge follows too. When the live
  stream drops (a network blip, an API restart), the page refetches once
  it reconnects, so changes made while it was down are not lost.
- **Paging through events no longer skips events that share a
  timestamp.** `GET /v1/events` and `GET /v1/sessions/:id` order events
  by time and then by id, so a page boundary that falls between two
  events with the same timestamp neither skips nor repeats one. The run
  drawer's "Show older events" sends the oldest event's id as the new
  `before_id` cursor next to `before`.
- **An event that names no model no longer reads "unknown".** A prompt,
  call or error without a model (Claude Code's prompt record over
  OpenTelemetry has none) shows a dash in its feed line and its Model
  row.
- **Custom directives are offered only where they run.** The run
  drawer's Directives tab appeared for any session whose flavor had
  registered directives, including an observe-only session and an
  enforcement-on Claude Code plugin session or Agent SDK run, which
  answer a custom directive with an error. It now needs a session whose
  client type runs custom handlers (a new `runs_custom_directives`
  field in the client type registry; only the sensor today).
- **The Fleet sidebar's directive trigger and Stop All work again, and
  reach only that agent.** Since sidebar rows became one per agent, the
  directive trigger looked directives up by the agent's id and never
  showed, and Stop All sent a flavor-wide stop keyed by that id, which
  the API answered with "no active sessions found for flavor". The
  trigger now lists the directives registered under the flavors the
  agent's sessions run as. Both controls address the agent: Stop All
  stops every live run of it that can take a stop, including runs the
  page has not loaded, and says how many it reached; a directive sent
  from the row reaches that agent's runs and never another agent's that
  share the flavor. Confirming either one no longer filters the Fleet to
  that agent as a side effect.
- **The Directives page's "Specific run" target reaches only that run.**
  The page sent the run's id with the directive's flavor, and the API
  sent the directive to every live run of the flavor. A `custom`
  directive that names a session now goes to that session alone; a
  flavor beside it only narrows the fingerprint check.
- **Streamed OpenAI and Anthropic calls store their response and report
  their tool calls.** With `capture_prompts` on, `create(stream=True)`
  stored the request but not the streamed text, and a `responses.create`
  call stored neither (its `input` was never captured); no raw stream
  emitted `tool_call` events. The sensor now assembles a raw stream with
  the SDK's own accumulator: a stream read to the end stores the response
  and emits its tool calls as a non-streamed call does, and a stream left
  early stores what had arrived. A Responses call stores its
  `instructions` and `input` ([#171](https://github.com/flightdeckhq/flightdeck/issues/171)).
- **OpenAI's `.stream()` helpers and streaming views are metered.**
  `chat.completions.stream()`, `responses.stream()` and
  `with_streaming_response` on either resource (and on the client) went
  through unintercepted; they now report like `create(stream=True)`, and
  the caller still gets the SDK's own stream objects
  ([#171](https://github.com/flightdeckhq/flightdeck/issues/171)).
- **Raw-response streaming calls are metered from the stream.**
  `with_raw_response.create(stream=True)` on chat completions and
  Responses recorded only the pre-call estimate; the stream the caller
  parses from the response is now metered as it is read, with its
  `streaming` block. langchain-openai takes this path with
  `include_response_headers=True` ([#173](https://github.com/flightdeckhq/flightdeck/issues/173)).
- **`client.beta.chat.completions.parse()` and `.stream()` are metered.**
  The structured-output path on the OpenAI SDK's beta resource went
  through unintercepted; it now reports like `chat.completions.parse()`,
  on every SDK release that has it
  ([#170](https://github.com/flightdeckhq/flightdeck/issues/170)).
- **litellm's `text_completion` and `responses` are metered, once per
  call.** `text_completion` / `atext_completion` and `responses` /
  `aresponses`, streaming included, were not wrapped: some routes were
  reported as a chat call by another interceptor and litellm's own httpx
  routes (Anthropic, the native Responses API) not at all. Each call now
  lands as one `post_call` with the usage of the shape that entry point
  returns, also where litellm serves it through the OpenAI SDK or bridges
  it between `responses` and `completion` or retries it through
  `fallbacks` (a fallback-served call names the model that answered;
  under a DEGRADE policy a call's fallbacks are dropped, so it runs only
  the degrade target); a
  litellm call a callback or custom provider makes during another is
  still reported on its own
  ([#170](https://github.com/flightdeckhq/flightdeck/issues/170)).
- **litellm calls made with positional arguments work under the patch.**
  `litellm.completion("gpt-4o", messages)` raised `TypeError` once
  `flightdeck_sensor.patch()` had run; every patched litellm entry point
  now takes its arguments as litellm does.
- **A streamed view call whose stream is never read is reported.** An
  async `with_streaming_response.create(stream=True)` whose stream was
  parsed but not iterated, or an async client's raw-view stream parsed
  and never iterated, emitted no `post_call`. It is now reported as an
  aborted stream with no chunks, on the pre-call estimate, when the view
  closes (or the stream is collected, or the session ends). A
  `stream=True` view call closed or dropped before `parse()`, its body
  never read, is reported the same way, with its `streaming` block
  ([#224](https://github.com/flightdeckhq/flightdeck/issues/224)).
- **A Responses MCP tool call names its server.** The `tool_call` event
  for an `mcp_call` output item carries the item's `server_label` as
  `server_name`, so the Events view's MCP server filter finds it
  ([#174](https://github.com/flightdeckhq/flightdeck/issues/174)).
- **The Helm chart's Ingress reaches ingestion and the API.** It
  forwarded `/ingest/...` and `/api/...` unchanged to services that only
  served `/v1/...`, so every sensor, plugin and dashboard call behind it
  got 404. Both services now also accept their own prefix, under any
  ingress controller.
- **Swagger UI opens from `/api/docs/` and `/ingest/docs/` on the compose
  stack.** nginx stripped the prefix, so Swagger UI's redirect pointed at
  `/docs/index.html`, which is the dashboard. nginx now forwards the path
  as sent, as the Helm chart's Ingress does.
- **A Claude Code sub-agent has one session start per run.** Its first
  interior hooks each sent another `session_start` beside the one from
  `SubagentStart` (two to four per sub-agent); one hook now sends it
  while the others skip. A sub-agent resumed with `SendMessage`, or
  woken by a background task it started, is another run of the same
  child session: it re-opens with a new start, which carries the message
  that resumed it, and the run's calls count toward its tokens.
- **A Claude Code model call whose POST failed is sent again.** The
  plugin marked a call sent before posting it and never retried it, so a
  call made while the server was unreachable (a stack restart, a 502) was
  lost, sub-agent calls included: one dev conversation lost 26 calls
  (7.6M tokens). The next hook now sends it, and a sub-agent's
  `session_end` too, after the sub-agent's calls; a call the server
  refuses as invalid is not retried. When the session ends, the plugin
  also sends the last calls of its sub-agents, such as one the user
  stopped before it reported them.
- **A Claude Code tool call whose POST failed is sent again.** A tool
  call was sent once, with an id the server made, so one made while the
  server was unreachable was lost (5 in the same dev conversation). Each
  tool event now carries an id derived from Claude Code's `tool_use_id`;
  when its POST fails, a later hook rebuilds it from the conversation's
  transcript and sends it, and the server stores it once.
- **A Claude Code call is reported only under the session it ran in.**
  After the plugin lost its markers (a reboot with its state in
  `$TMPDIR`), a resumed conversation re-sent unsent calls under the new
  session, dated before that session began. A session started with this
  release sends only the calls made since it began; a call still unsent
  when its session ended is no longer sent later.
- **The Helm chart's dashboard pod starts.** The chart ran every pod as
  uid 1000, but the dashboard image's nginx runs as its own user (uid
  101) and could not create its cache directory, so the pod
  crash-looped. The dashboard pod now runs as uid 101.
- **A parent agent no longer vanishes from the Fleet when its
  sub-agent's session starts first.** When a sub-agent's `session_start`
  reached the worker before its parent's (an OpenTelemetry export
  carrying both, a plugin retrying a failed root start, a framework
  spawning a sub-agent at once), the parent's session was stored but
  never counted, so the parent agent read 0 sessions and the Fleet hid
  it, active session and all. The session now counts once, whichever
  start arrives first; a parent whose start never arrives is counted by
  its first other event, its end included; and the Fleet keeps an agent
  that has a recent session even when its count reads 0. On an existing
  deployment, `POST /api/v1/admin/reconcile-agents?orphan_threshold_secs=0`
  recomputes the counts already wrong from the stored sessions and
  deletes nothing.

### Changed

- **The README shows the product, then one install command per
  platform.** It opens with a screenshot of the fleet view, then
  `curl -fsSL https://flightdeck-hq.com/install.sh | sh` under **Linux
  and macOS** and `irm https://flightdeck-hq.com/install.ps1 | iex`
  under **Windows**, then `flightdeck`, connecting Claude Code and a
  Python agent, what you get, coverage and self-hosting in their short
  form: 201 lines and 17 commands, from 590 and 44.
  `scripts/readme-budget.sh` now fails CI unless each platform has its
  install block of one command on one line, when anything but
  `flightdeck` shows beside them, and when a section or the whole goes
  over (Install 3 visible commands, Connect your agents 4, Self-hosting
  6, 20 in all with the channels folded in `<details>`, 300 lines).
  `guides/windows.md` covers Flightdeck on Windows: the installer,
  running it, its data, upgrading and removing it, and agents from
  PowerShell. The reference material moved as it
  was, each page linked from where it stood: the coverage matrices and
  the not-planned list to `guides/coverage.md`, the feature descriptions
  to `guides/features.md`, Compose, Helm and backups to
  `guides/self-hosting.md`, the two OpenTelemetry sections to
  `guides/opentelemetry.md`, the MCP Protection Policy to
  `guides/mcp-protection-policy.md`, Identity and the Sensor reference to
  `sensor/README.md`. The images are new and show invented agents only
  (`assets/readme/`, made by `scripts/demo_seed.py` and
  `scripts/readme_images.mjs`); the three demo GIFs of May are gone.
- **One release pipeline builds every artifact from the tag.** A `vX.Y.Z`
  tag runs goreleaser for the six binaries, the GitHub release (notes
  from this file) and the Homebrew formula, publishes `flightdeck-cli`
  and `flightdeck-sensor` to PyPI, scans and pushes the
  `flightdeckhq/flightdeck` image, and then runs the install gate: the
  published artifacts are installed on fresh Linux, macOS and Windows
  runners through every channel, started with no database configured,
  sent one event, read back, stopped and started again on the same data
  to find the session still there; one Linux leg repeats that against a
  Postgres.
  `govulncheck` on the Go modules replaces the per-image scans. A
  `vX.Y.Z-rc.N` tag is a dry run of the same pipeline.
- **Go 1.27.4.** The services, their images, the development stack and CI
  build with Go 1.27.4, which fixes a `net/http` vulnerability in the
  standard library (GO-2026-6859). No Flightdeck code path reaches the
  affected function; the bump keeps the vulnerability scan green.

- **One storage boundary, SQLite as the default backend.** A new Go module
  `storage` opens SQLite (`sqlite://<path>`, pure Go, WAL, one writer
  connection) or Postgres (`postgres://…`) behind `database/sql`, names
  the dialect so a store can pick its query set, and carries a `Bus`
  that replaces direct LISTEN/NOTIFY (Postgres notifications or
  in-process channels). The schema migrations moved from
  `docker/postgres/migrations/` to `storage/migrations/postgres/` and are
  embedded in the binaries; SQLite starts from a baseline equal to the
  current Postgres schema and every later change lands as a pair with
  the same number in both directories (`scripts/check-migration-pairs.sh`
  and a schema parity test keep them in step). `make test-go-db` runs the
  Go database tests on both backends (`FLIGHTDECK_TEST_BACKEND`). The
  ingestion API runs whole on either backend: token validation and the
  revocation listener (which learns of a revoked token through the Bus),
  session attachment and the re-attachment stamp, directive lookup, the
  OpenTelemetry GenAI staging store and its assembler, and the Claude
  Code OpenTelemetry session reads. On SQLite the one writer connection
  stands in for Postgres' row locks: a claim, a mark or a sweep runs
  after any ingest in progress commits instead of skipping the rows it
  holds. Text neither backend can store (U+0000, an unpaired surrogate
  escape) is replaced with U+FFFD on both. The workers run on either
  backend too: every write of the event pipeline (agents, sessions,
  events and their content, the reconciler, the orphan reaper, the
  model-id backfill) and the processor's reads, with the JSON mutations
  (the framework and MCP server appends) behaving identically on both,
  and the fleet notifications go through the Bus. The workers apply the
  embedded migrations at start, so `FLIGHTDECK_MIGRATIONS_DIR` and the
  compose mount of the migrations directory are gone; every id the
  workers store is canonical lower-case UUID text.
- **The docs state per framework what the sensor and the OpenTelemetry
  receiver each cover.** ARCHITECTURE.md ("Framework support"), the
  README and the sensor README carry one matrix: whether the sensor
  meters a framework's LLM calls, whether it opens sub-agent sessions
  (yes, planned or no), whether the OpenTelemetry GenAI receiver maps
  it, and what each path gives. The README gains a section on sending
  Pydantic AI, Strands, OpenAI Agents SDK and Google ADK telemetry to
  Flightdeck. They now say plainly that Gemini (`google-genai`) and boto3
  Bedrock Converse are not supported (both on the roadmap), and that
  BAML, Letta, MetaGPT and CAMEL are not supported; an earlier sentence
  claiming the sensor counts Gemini's thinking tokens is corrected. They
  also say that LangGraph child sessions come only from nodes whose
  action is a plain callable, so LangChain's `create_agent` and Deep
  Agents, whose nodes are Runnables and a `ToolNode`, open none.
- **The sensor's framework labels match the OpenTelemetry receiver's,
  and it recognises more frameworks.** Google ADK (`google_adk`), the
  OpenAI Agents SDK (`openai_agents`), Strands (`strands`) and Pydantic
  AI (`pydantic_ai`) get the labels the GenAI dialect stamps, so the
  analytics `framework` dimension counts a framework's sensor and
  OpenTelemetry sessions together. Deep Agents, Agno, Microsoft Agent
  Framework (`agent_framework`), Semantic Kernel and the Claude Agent SDK
  are recognised. The `autogen` import name, which AG2 owns, now reports
  `ag2`; `autogen` means Microsoft's `autogen_agentchat` /
  `autogen_core`, or AutoGen 0.2 when `pyautogen` below 0.3 or (with no
  AG2 distribution) `autogen-agentchat` below 0.4 installed `autogen`.
  A framework is listed before the ones it is
  built on, so a LangGraph application reports `langgraph` where it
  reported `langchain`. A version missing from a module is read from its
  installed distribution. Sessions recorded before the upgrade keep
  their labels; they are not backfilled.
- **The analytics `framework` dimension groups by framework, not by
  version.** `GET /v1/analytics?group_by=framework` returned one series
  per versioned `context.frameworks` entry (`langchain/0.3.27`,
  `langchain/1.6.10`); it now returns one per label (`langchain`), so a
  framework is one series across versions and whether the sensor found
  it at `init()` or later. The OpenTelemetry and sensor sessions of a
  framework share it too.
- **The `FLIGHTDECK` NATS stream is bounded, and replicated under
  Helm.** It used to keep every event ever published. Ingestion now
  applies a 72-hour age limit and a 5 GiB size limit at startup
  (`FLIGHTDECK_NATS_STREAM_MAX_AGE_HOURS`,
  `FLIGHTDECK_NATS_STREAM_MAX_SIZE_MIB`; Helm
  `nats.jetstream.stream.*`, 30 GiB in `values.prod.yaml`), to an
  existing stream in place, and the Helm chart keeps 3 copies of it on a
  NATS cluster of 3 or more servers. The first start after upgrading
  removes the events older than 72 hours, or beyond 5 GiB, from the
  stream; they were processed long ago and Postgres keeps them. At a
  limit the stream removes its oldest events, processed or not: events
  the workers have not processed are lost when the workers are down
  longer than 72 hours or fall more than 5 GiB behind, and the workers
  log how many at their next start. Ingestion now owns the stream and
  the workers wait for it rather than create it; upgrade both together,
  since a worker or ingestion of an earlier release restarted against
  the updated stream fails its own stream setup until it is upgraded
  (D253; [#169](https://github.com/flightdeckhq/flightdeck/issues/169),
  part of [#178](https://github.com/flightdeckhq/flightdeck/issues/178)).
  **Rolling back:** an earlier ingestion or worker cannot start on the
  updated stream. Reset it first with the NATS CLI, `nats stream edit
  FLIGHTDECK --max-age=0 --max-bytes=-1 --discard=old --replicas=1
  --force` (add `-s <your NATS URL>`), which restores unbounded
  retention and a single replica, then start the earlier release.
- **The analytics `tokens` metric and the per-agent summary count
  embeddings calls**, which the session and agent totals and the cost
  already did, so every token total agrees
  ([#172](https://github.com/flightdeckhq/flightdeck/issues/172)).
- **The contract for OpenTelemetry GenAI frameworks is written down.**
  ARCHITECTURE.md (OTLP ingest > GenAI dialect) and D246 describe how
  the ingestion API will map the GenAI spans of Pydantic AI, Strands
  Agents, the OpenAI Agents SDK and Google ADK; the receiver does not map
  them yet. Ingestion stages a trace's spans in Postgres and assembles
  them once the run has ended, so a run appears in Fleet 3 to 30
  seconds after it ends, already closed and with its real start and end
  times. Each named agent is a session, an agent called as a tool is a
  child session, and agents that hand off are sibling sessions with an
  `agent_handoff` signal. The sessions are `client_type=otlp`, observe
  only, with the framework in `context.frameworks`; set
  `OTEL_RESOURCE_ATTRIBUTES=flightdeck.flavor=<app>,host.name=<host>` to
  keep two apps' agents apart. Content stays off unless the exporter
  sets `flightdeck.capture_prompts=true`, and captured content waits in
  a staging table only until its trace is assembled
  ([#184](https://github.com/flightdeckhq/flightdeck/issues/184)).
- **The sensor patches each SDK when the application first imports it.**
  `import flightdeck_sensor` imported every installed SDK it can patch
  (and `patch()` the agent frameworks), so an application paid for
  litellm, mcp, anthropic and openai whether it used them or not, and
  litellm fetched its price list from GitHub. `import flightdeck_sensor`,
  `init()` and `patch()` now import none of them: an SDK already imported
  is patched at once, and one imported later is patched as it is
  imported, so the order of the imports no longer matters. A reloaded
  litellm stays patched
  ([#183](https://github.com/flightdeckhq/flightdeck/issues/183)).
- **The plugin trims a sub-agent's role the way the sensor does.** A role
  that starts or ends with U+001C to U+001F or U+0085 now has those
  trimmed, and U+FEFF is kept, so the sensor, the plugin and OTLP ingest
  derive the same agent id. Only roles with those characters at an edge
  get a different id than before.
- **Ingestion checks the streaming fields and the error type.** A stream
  outcome, abort reason or error type the server does not know
  (`streaming.final_outcome`, `streaming.abort_reason`, an `llm_error`'s
  `error.abort_reason` or `error.error_type`) is stored as `other`, and
  the ingestion log counts such values, so a client newer than the server
  still has its events and tokens counted.
  A negative or fractional `partial_chunks`, `partial_tokens_input`,
  `partial_tokens_output` or `chunk_count`, a negative stream timing, a
  value of the wrong type, or a `streaming` block or `llm_error` `error`
  that is not an object is refused with 400
  ([#176](https://github.com/flightdeckhq/flightdeck/issues/176)).
- **Ingestion refuses a field name in the wrong case.** The worker reads
  field names ignoring case, so a key such as `TOKENS_INPUT` or
  `Streaming` used to skip ingestion's checks and still be stored as
  `tokens_input` or `streaming`. A key that differs from a field name
  only in case, at the top level, in `incoming_message` /
  `outgoing_message`, in `streaming` or in an `llm_error`'s `error`, is
  now refused with 400; any other unknown key is handled as before.

- **Docker Compose runs the one `flightdeck` image.** `docker compose
  -f docker/docker-compose.yml up -d` starts one container: SQLite, its
  data on a named volume, the port published on `127.0.0.1:4000`.
  Layering `-f docker/docker-compose.postgres.yml` on it adds a
  Postgres, and compose refuses to start it until `POSTGRES_PASSWORD`
  is set. The first start mints the access token, since the container
  does not listen on loopback: it is in the start-up block (`docker
  compose logs flightdeck`) on that start, and `curl -s
  http://localhost:4000/runtime-config.json` returns it on every start.
  `FLIGHTDECK_PUBLISH_HOST` and `FLIGHTDECK_PUBLISH_PORT` move the
  published address; `FLIGHTDECK_DOMAIN`, with ports 80 and 443
  published, serves TLS from the binary. The container has no
  healthcheck (the image has no shell to run one). An install of the
  earlier compose files keeps its data by setting
  `FLIGHTDECK_DATABASE_URL` to its Postgres.
- **The Helm chart runs the one image as a StatefulSet.** With the
  default values it is one pod and nothing else: SQLite and the
  embedded bus on the pod's own volume. `postgres.enabled=true` with
  `postgres.password` runs the chart's Postgres, and
  `postgres.externalUrl` uses yours. More than one replica, or the HPA,
  needs a Postgres and a NATS the pods share (the chart's cluster with
  `nats.auth.token`, or the new `nats.externalUrl`), and the render
  refuses anything else with the reason: on SQLite or the embedded bus
  every pod would have data of its own. The chart's Postgres gets
  `max_connections` for 80 connections per pod it may run
  (`postgres.maxConnections` overrides it upwards). The values
  `api.*`, `ingestion.*`, `workers.*` and `dashboard.*`, the JWT and
  admin secrets and the migrations ConfigMap are gone; `flightdeck.*`
  replaces them. **An existing release must set `postgres.enabled=true`
  to stay on the chart's Postgres**: it was implied before, and without
  it the pods start on an empty SQLite database (the Postgres volume
  claim stays). `kubectl logs <release>-flightdeck-0` shows the token
  of the first start, as the install notes say. Every secret can come
  from a Secret you created (`postgres.externalUrlSecret`,
  `postgres.passwordSecret`, `nats.externalUrlSecret`,
  `nats.auth.tokenSecret`) instead of a value. An upgrade that would
  move the release to another database fails unless
  `allowDatabaseChange=true`, since the chart does not move data. The
  pods set `FLIGHTDECK_ALLOWED_HOSTS` to the Service, pod and Ingress
  names (`flightdeck.extraAllowedHosts` adds more). Every pod runs under
  the default seccomp profile, the bundled Postgres and NATS with a
  read-only root filesystem; images can be pinned by digest;
  `flightdeck.extraEnvFrom` and an optional NetworkPolicy for the
  metrics ports are new, and `flightdeck.extraEnv` refuses a name that
  reads like a secret. `flightdeck.dashboardTokenSecret` gives every
  pod one dashboard token you supply, mounted from your Secret as the
  file `FLIGHTDECK_DASHBOARD_TOKEN_FILE` names. Resource names are
  built on the release name cut to 43 characters, so a long release
  name no longer renders a Service or StatefulSet name Kubernetes
  refuses; a release of an earlier chart with a longer base gets new
  Postgres and NATS names (the README says how to keep the Postgres
  data; the NATS rename loses only the events still queued).
- **`make dev` runs the binary from source.** The contributor dev
  stack is the `flightdeck` binary built from the checkout, with the
  dashboard embedded, on `127.0.0.1:4000` beside one Postgres
  container; `make dev DB=sqlite` runs it with no container, and `make
  dev-restart` rebuilds it. An existing dev database carries over:
  `make dev` stops the six service containers of the earlier stack once
  the workers have drained, and leaves the Postgres container and
  every volume as they are (CONTRIBUTING.md has the steps). It builds
  before it stops anything, so a build that fails leaves the earlier
  stack, or a running binary, serving. `make dev-reset` stays the only
  command that deletes data; on Postgres it says how many sessions and
  events it is about to delete, and a database with more than a test
  seed is deleted only with its name (`make dev-reset
  FLIGHTDECK_DEV_CONFIRM=docker` on Postgres, `sqlite` on SQLite);
  it refuses while another client uses the database (a stack of
  another dev dir on another port, a psql session). The commands
  leave another checkout's
  containers alone: from a second checkout on the same compose project
  `make dev` and `make dev-reset` refuse and `make down` stops only
  its own binary. `make
  migrate-local-up` and `make migrate-local-status` are gone: the
  binary migrates at every start. CI runs the integration suite
  against this stack on Postgres 16, Postgres 18 and SQLite; the four
  tests that pause the worker container run against a split test stack
  of the three services (`make test-split`), in a CI leg of their own.
  `make test-e2e` runs the browser suite against the stack `make dev`
  started, a second stack on other ports included: the specs take the
  address and the Postgres container from the stack's state.

### Removed

- **The per-service Docker images are no longer published.**
  `flightdeckhq/flightdeck-ingestion`, `-workers`, `-api` and
  `-dashboard` are replaced by the one `flightdeckhq/flightdeck` image,
  which Docker Compose and the Helm chart run. Their Dockerfiles, the
  nginx front door (`docker/nginx`), the compose production and E2E
  overlays and the chart's per-service templates are gone with them.

## v0.8.0 — 2026-10-31

Claude Code sessions are priced the way Claude Code bills them, and the
plugin reports much more of what a session does. A session on a Pro or
Max plan no longer shows an estimated cost because an
`ANTHROPIC_API_KEY` sits unused in the environment, and a sub-agent is
billed as the session that spawned it. The timeline now shows API
errors, compactions, model switches, permission prompts and auto-mode
denials, notifications, slash commands, tasks, directory and settings
changes, and MCP servers' requests for input, and a sub-agent carries
the prompt it was given and the report it returned. The plugin's
server and token are plugin options, and the hooks that only report
run asynchronously, so they no longer hold up Claude Code.

### Added

- **Pretty and Raw views for every box in the Prompts panel.** The
  system prompt, each message, each tool and the response each have
  their own Pretty / Raw toggle. Pretty renders content blocks for
  reading (text, tool calls with their inputs, parsed tool results) and
  indents and highlights any JSON, including a string that holds JSON;
  Raw shows the value exactly as stored, wrapped at the box's width
  rather than scrolling sideways.
- **The Claude Code plugin's server and token are plugin options.** Set
  them in `/plugin` (select flightdeck, then **Configure options**);
  Claude Code keeps the token in its credential store.
  `FLIGHTDECK_SERVER` and `FLIGHTDECK_TOKEN` still work and override the
  saved options.

- **A remembered MCP approval shows the server and the Claude Code
  permission mode it was given in.** When a Claude Code user approves
  an MCP server the allowlist does not cover, the event now records
  the session's permission mode (for example `bypassPermissions`), and
  the dashboard lists the server, its URL, the approval time, the mode
  and the fingerprint instead of a bare event type. Its badge reads MCP
  SERVER APPROVED.

- **Claude Code API errors reach the dashboard.** When a turn ends on an
  API error (a rate limit, an overload, an authentication or billing
  problem, an unknown model), the plugin reports it as an `llm_error`
  with the error type, so Claude Code sessions show in the error views
  next to sensor agents.

- **Claude Code compactions and model switches show on the timeline.**
  A new `session_signal` event marks when a compaction starts and
  finishes (with Claude Code's summary when prompt capture is on) and
  when the session's model changes, with what asked for the switch and
  Claude Code's estimate of the cache it costs. Compactions are no longer
  reported as a `compact_context` tool call.

- **Claude Code permission prompts, auto-mode denials and notifications
  show on the timeline.** Each is a `session_signal`: a permission prompt
  names the tool (and its command or file while tool-input capture is
  on), an auto-mode denial adds the classifier's reason, and a
  notification says what Claude Code is waiting for, such as a pending
  permission prompt or your next message.
- **Claude Code slash commands, tasks, directory and settings changes
  show on the timeline.** Each is a `session_signal`: a slash command or
  MCP prompt names the command (its arguments while prompt capture is
  on), a task created or completed carries its id and the teammate in an
  agent team (its subject and description while prompt capture is on),
  a directory change gives both paths, and a settings change names the
  settings and the file. Claude Code runs a plugin's directory-change hook
  only when your own settings register one, so the plugin also notices a
  change from the directory each hook runs in.
- **MCP servers' requests for input show on the Claude Code timeline.**
  When an MCP server asks you to fill in a form or open a URL, the session
  records the request and whether you submitted, declined or cancelled
  it; the message, the URL and what you entered only while prompt
  capture is on. The plugin only observes: it never answers for you.

### Fixed

- **Claude Code sessions on a subscription are no longer priced as API
  usage when an `ANTHROPIC_API_KEY` is in the environment.** Claude Code
  uses such a key in an interactive session only if you approved it, but
  the plugin's `claude auth status` check reported it either way, so a
  Max or Pro session (and especially its sub-agents) showed an estimated
  cost. The plugin now follows Claude Code's rule, and a sub-agent is
  billed as the session that spawned it.
- **Claude Code sub-agents show the prompt they were given and the report
  they returned.** Claude Code's sub-agent hooks carry neither message,
  so the child session's incoming and outgoing messages were always
  empty; the plugin now reads them from the files Claude Code writes for
  each sub-agent, and parallel sub-agents each get their own prompt.
- **A fork sub-agent no longer takes the parent's tokens.** A fork starts
  from a copy of the parent's history, and its session claimed the
  parent's turn that launched it; that turn now stays with the parent.
- **The event drawer's Neighbors tab shows the events around the open
  event.** It listed the session's oldest events, so on a long session
  the open event and its real neighbours were missing.
- **A sensor event with very large captured content is no longer
  lost.** The sensor posted any event as it was, so a call whose
  captured prompt, response or sub-agent message took it past the
  server's 1 MiB limit was rejected along with its token counts. It now
  cuts the content to fit, as the Claude Code plugin does, and the cut
  text ends with `… [flightdeck: kept N of M bytes to fit the event
  size limit]`.
- **A Claude Code API error no longer shows as a model call.** Claude
  Code records a failed turn as a stand-in message with no tokens; the
  plugin reported it as a zero-token `post_call` with no model. It is
  now skipped.
- **A Claude Code model call with very large captured content is no
  longer lost.** An event over the server's 1 MiB limit was rejected,
  and the call's token counts with it. A prompt, tool result or
  sub-agent message long enough to cross it is now cut to fit, and the
  cut text ends with `… [flightdeck: kept N of M bytes to fit the event
  size limit]`.

### Changed

- **The roadmap moved from the README to GitHub issues.** Planned work is
  tracked as issues labelled `roadmap`, with v0.8.0 and v0.9.0 milestones;
  react with :+1: on the ones you need. The README links to the list.
- **The Claude Code plugin's reporting hooks no longer make Claude Code
  wait.** The hooks that only report (prompt submit, non-MCP tool use,
  tool failures, turn end, notifications, permission prompts and
  subagents) run asynchronously, which saves
  about 200 ms per prompt, tool call and turn end. A hook stops flushing
  a transcript backlog after 25 s and leaves the rest to a later hook;
  the end-of-session sweep sends any turn a cancelled hook had claimed
  but not sent.
- **Claude Code plugin hooks time out in seconds, not minutes, and
  `PreToolUse` runs for MCP tools only.** Each hook sets an explicit
  timeout sized for its normal worst case (10 to 30 seconds; Claude
  Code's default is up to 600), so a wedged CLI or an unreachable server cannot hold
  a session. `PreToolUse`, which only gates MCP tools, is registered for
  `mcp__` tools, so no hook process starts for other tool calls.

- **The Claude Code plugin keeps its state across reboots.** Its markers
  and caches move from `$TMPDIR/flightdeck-plugin` to the persistent data
  directory Claude Code gives each plugin
  (`~/.claude/plugins/data/<plugin id>/state/`), so a resumed
  conversation no longer re-sends its history after a reboot. Files no
  hook has used for seven days are pruned once a day, the per-turn
  markers are empty files, and git is probed once per session instead of
  on every hook. The SessionEnd worker log moves with the rest. On a
  Claude Code that does not set `CLAUDE_PLUGIN_DATA` the old location is
  used.

## v0.7.1 — 2026-10-29

Claude Code model calls are counted once, and `client_type` becomes a
registry of nine values with per-type defaults. Before this release a
reboot made the Claude Code plugin re-send the history of every resumed
conversation, which inflated Claude Code token totals. The registry
reserves values for the coding agents and the OpenTelemetry receiver on
the Roadmap, so adding those integrations needs no schema change.

**Upgrade notes**

- Two schema migrations (000032 and 000033) apply when the workers
  start. They replace the `client_type` constraints on `agents` and
  `sessions`, and 000033 validates them against existing rows in its
  own transaction.
- Update the Claude Code plugin (`/plugin`, then restart Claude Code).
  The duplicate fix needs both sides: the plugin gives each model call a
  stable event id and the workers drop an id they have already stored.
  An older plugin sends `post_call` without an id, so each copy it
  re-sends is still stored as a new event.
- Duplicates stored before the upgrade stay in the database, so Claude
  Code token totals for those days remain overstated.

### Added

- **Client types are a registry of nine values.** `client_type` now
  accepts `claude_code`, `flightdeck_sensor`, `claude_agent_sdk`,
  `codex`, `copilot`, `opencode`, `gemini_cli`, `cursor` and `otlp`
  (migrations 000032 and 000033 widen the constraints on `agents` and
  `sessions`). Ingestion and the `client_type` filters on
  `GET /v1/agents` and `GET /v1/sessions` accept all nine. Each type
  carries defaults: a billing mode for calls that arrive without one
  (`subscription` for Claude Code, Codex CLI, GitHub Copilot and
  Cursor, `metered` for the rest), whether the client can act on
  directives, and whether the worker withholds a failed tool call's
  error text when capture is off. Only `claude_code` and
  `flightdeck_sensor` have an emitter today; the other values are
  reserved for the integrations on the Roadmap. The list's one source
  is `contracts/client_types.json`.
- **The dashboard reads client types from the registry.** The client
  pill, the client facet and the Stop button gating use each type's
  label, colour and directive default. The facet lists only the types
  present in your data, and a session with an unknown or missing
  `client_type` shows no pill.

### Changed

- **The decision log is split.** D001-D213 are frozen in
  `DECISIONS-ARCHIVE.md`; `DECISIONS.md` records only decisions that
  change a contract, the schema or a trust boundary, or that reject an
  alternative someone would propose again.

### Fixed

- **A Claude Code model call is counted once.** The plugin remembers
  which transcript turns it has sent in files under `$TMPDIR`, which a
  reboot clears, so after a restart a resumed conversation re-sent its
  whole history under a new session. Those copies inflated token totals
  (about a quarter of all Claude Code tokens on a long-running machine).
  Each call's `post_call` now carries an id derived from its message id,
  and the worker drops an event whose id it has already stored, before
  adding any tokens.

## v0.7.0 — 2026-10-26

The token and cost model release. Every LLM call now carries what it
cost to make and how it was billed: reasoning tokens, the one-hour share
of cache writes, the requested and served model ids, the provider, the
billing mode (`metered`, `subscription`, `local`), the platform that
served it, and any cost a gateway or client reported. Estimated cost
prices each metered call from litellm's per-model price list (with your
`pricing.yaml` on top) on the platform that served it, and leaves
subscription and local calls out instead of pricing them. Model ids are
stored in one canonical form, a token policy can only degrade to a
current, priced model, and the dashboard says what each cost figure
includes.

**Upgrade notes**

- Three schema migrations (000029 to 000031) apply when the workers
  start. Migration 000030 adds the index a background backfill uses to
  rewrite the `model` of existing events and sessions into canonical
  form; on a large database the backfill runs for a while after the
  upgrade, in batches, while the service keeps serving.
- Estimated cost now counts metered calls only. Claude Code sessions on
  a Claude subscription are no longer priced, so cost figures that
  included them drop. An organisation billed per token for Claude Code
  sets `FLIGHTDECK_BILLING_MODE=metered` in the plugin's environment.
- `pricing.yaml` is now an override layer on top of the embedded price
  list. A version 1 file (`models:`) still loads and is read as
  overrides; see the file's header for the version 2 format.
- `POST /v1/policies`, and a `PUT` that changes `degrade_to`, now reject
  a `degrade_to` that `GET /v1/pricing/models` does not list. Existing
  policies keep their stored value and stay editable.
- To send the new fields, upgrade the sensor
  (`pip install -U flightdeck-sensor`) and update the Claude Code plugin
  (`claude plugin update flightdeck@flightdeck-plugins`; marketplace
  installs do not update themselves). Older clients keep working; their
  events get the provider and billing mode the worker infers. For Claude
  Code that inference is always `subscription`, so until the plugin is
  updated, sessions on an API key, Bedrock, Vertex AI or Foundry show no
  cost (an older plugin does not read `FLIGHTDECK_BILLING_MODE`).

### Added

- **Token and cost fields on LLM events.** Events can carry reasoning
  tokens, one-hour cache writes, the requested and served model ids,
  the provider, the billing mode (`metered`, `subscription`, `local`),
  the serving platform, a cost reported by a gateway or client, and the
  service tier, speed, data residency, server-tool counters and stop
  reason. Ingestion validates them, the worker stores them (migration
  000029 adds the `events` columns and the `model_pricing` table), and
  `GET /v1/sessions/:id` and `GET /v1/events` return them. The sensor
  and the Claude Code plugin send them and estimated cost uses them
  (below).
- **The sensor reports the token, model and cost fields.** Every
  Anthropic, OpenAI and litellm `post_call` now carries the requested and
  served model ids, reasoning tokens (Anthropic thinking, OpenAI
  reasoning), the one-hour share of Anthropic cache writes, the service
  tier, speed, data residency, server-tool counters and stop reason the
  response reports, and the billing mode. The vendor is stamped where
  the endpoint settles it (Anthropic's clients; the OpenAI SDK against
  OpenAI or Azure OpenAI), OpenAI calls now report their platform
  (`openai`, `azure` or the server's host) like Anthropic calls do, a
  Vertex AI client reports its regional or global scope, and litellm's
  own computed cost is sent as an agent-reported cost. Calls to a model
  server on this machine are `local`; `init(billing_mode=...)` or
  `FLIGHTDECK_BILLING_MODE` overrides the detection.
- **The Claude Code plugin reports the token, model and cost fields.**
  Each `post_call` now carries the thinking tokens, one-hour cache
  share, service tier, data residency, web search counts and stop
  reason from the transcript, the model as requested and served, and
  the session's billing mode and platform. The plugin decides them once
  at session start from `claude auth status` and the Bedrock / Vertex
  AI / Foundry variables: a Claude subscription login is
  `subscription`, an API key or a cloud provider `metered`.
  `FLIGHTDECK_BILLING_MODE` overrides the detection, which is the way
  to have a subscription that runs on extra usage priced.
- **Estimated cost follows the billing mode and the per-model price
  list.** Analytics `estimated_cost`, the per-agent summary and the
  Agents page count metered calls only: Claude Code tokens on a
  subscription are no longer priced (they were counted before), local
  models cost nothing, and a cost a gateway or client reported is used
  as is. Each call is priced from `model_pricing` with its own cache
  read, five-minute and one-hour cache write, reasoning, long-context,
  priority, batch / flex, fast-mode, data-residency and regional rates
  and web search fees, on the platform that served it (Bedrock, Vertex
  AI, Azure, Foundry or the provider's own API). `embeddings` calls are
  priced too. Cost responses add `models_unpriced` and `billing_modes`
  beside `partial_estimate` (inside `totals` on the agent summary). The
  `provider` dimension reads the stored provider and matches bare `o1` /
  `o3` ids to OpenAI. The API's database connections run with JIT off.
- **Prices come from litellm's price list.** The API embeds a pruned
  copy of litellm's `model_prices_and_context_window.json` (about 800
  priced rows across the providers' own APIs, Bedrock, Vertex AI, Azure
  OpenAI and Foundry, with per-model cache, one-hour cache, reasoning,
  priority, long-context and fast-mode rates) and writes it, with your
  `pricing.yaml` overrides, into the new `model_pricing` table at
  startup, retrying until the workers' migrations have created it.
  `make pricing-refresh` regenerates the copy. `pricing.yaml`
  becomes the override layer (version 2: `overrides`, `aliases`,
  `multipliers`, `server_tools`); a version 1 `models:` list still
  works and is read as overrides. Migration 000031 adds the per-model
  fast-mode column.
- **Canonical model ids.** The worker stores one canonical id per model
  however a client spelled it (Bedrock inference profiles, Vertex
  `@version` ids, gateway prefixes such as `openrouter/anthropic/...`,
  dotted Claude versions), keeping the raw id as `model_requested`. It
  also fills the provider and the billing mode (`subscription` for
  Claude Code, `metered` otherwise) when the client sent none. A
  background backfill rewrites events and sessions stored before this,
  so the `model` analytics dimension stops splitting one model across
  several spellings (migration 000030 adds the index it uses).
- **`GET /v1/pricing/models`.** Lists the models a token policy may
  degrade to: current chat models priced on each provider's own API.
  The policy editor's degrade-to list now comes from it instead of a
  list built into the dashboard.
- **`pricing.yaml` overrides take `deprecated_on`.** The retired models
  the file prices for historical sessions now carry their retirement
  dates, so they are no longer offered as degrade targets.

### Changed

- **Dashboard: Tailwind CSS 4.** The dashboard builds with Tailwind 4.3
  through `@tailwindcss/vite` (replacing PostCSS and autoprefixer) and
  tailwind-merge 3; the colour tokens move from `tailwind.config.js` into
  a CSS `@theme` block. Pages, drawers, hover states and cursors look and
  behave as before in both themes. Small visible changes: the `Ctrl K`
  hint in the search box uses the dashboard's mono font, the stop-confirm
  buttons fade slightly on hover, and the Settings token-name field's
  focus ring uses the primary colour like the other inputs.
- **A policy's `degrade_to` must be a current, priced model.**
  `POST /v1/policies`, and a `PUT` that changes `degrade_to`, return 400
  when it is not one of the models `GET /v1/pricing/models` lists. A
  typo or a retired id used to turn a DEGRADE decision into failing
  calls. A `PUT` that keeps the stored value is not re-checked, so
  existing policies stay editable.
- **Dashboard cost reads the billing mode.** The Agents table's Cost
  (7d) cell and the per-agent modal's Cost tile show `Subscription`
  when every call in the window ran on a subscription, the metered
  amount otherwise (`$0.00` instead of an em-dash when nothing was
  spent, `<$0.001` instead of `$0.000` for a fraction of a cent), and
  a `*` marker whose tooltip names unpriced models or
  excluded subscription calls. A Claude Code agent on an API key now
  shows its cost. The Analytics Estimated Cost note says when
  subscription calls are left out and names the unpriced models, and
  an empty chart says why it is empty.
- **Dashboard providers.** The dashboard's provider detection now
  follows the API's rule (fine-tunes, Bedrock vendor prefixes, the
  wider Mistral, Google and OpenAI families) and knows DeepSeek, with a
  test against the shared model-id vectors. Google, Mistral, Meta and
  DeepSeek show their brand marks instead of a generic icon. The
  Analytics summary row shows a card for every provider that used
  tokens, not only Anthropic and OpenAI.
- **Event detail shows the call's token, serving and cost detail.** An
  LLM call's summary in the event drawer, the session drawer's expanded
  row and its full-detail view now lists cache reads and writes (with
  the one-hour share), reasoning tokens, the stop reason, the requested
  or served model id when it differs, the billing mode, the platform,
  the service tier, speed and inference geo and scope, server tool
  counts, and a reported cost with who computed it. An embeddings
  call shows the same model, billing, serving and cost rows. Each row
  appears only when the client reported the field.

### Fixed

- **The API reference lists the errors an endpoint really returns.**
  Every authenticated endpoint now documents the 401 a missing or
  invalid token gets, and the event content endpoint documents the 400
  for a missing event id. The MCP policy audit-log, metrics and
  apply-template endpoints no longer list a 403 they never return.
- **A session's last call no longer loses its tokens at teardown.** The
  sensor sends a run's last `post_call` and its `session_end` back to
  back, and when a worker applied the end first, the call's tokens never
  reached the session's or the agent's total (its event row was stored,
  so cost analytics still counted it). A call published before the end
  now adds its tokens to the closed session; the session stays closed.

## v0.6.0 — 2026-10-24

The currency and correctness release. A security fix (revoked access
tokens stopped working only after up to a minute), about fifty fixes
across the Claude Code plugin, the sensor, the workers and the dashboard,
broader SDK coverage (anthropic 2.x and openai 3.x, mcp 2.x, litellm
streams, OpenAI structured outputs and Responses tool calls), and a
toolchain refresh: Python 3.11 to 3.14, React 19, Node 24, Go 1.27,
nginx 1.30, current GitHub Actions, a release image scan and Dependabot.

**Upgrade notes**

- The sensor needs Python 3.11 to 3.14 (3.10 is no longer supported)
  and `pydantic>=2.10,<3`. Its extras raise their floors: `anthropic>=0.86`,
  `litellm>=1.83.0` and `mcp>=1.28` (mcp 1.x and 2.x are both supported).
- A password in `FLIGHTDECK_POSTGRES_URL` or Helm's
  `postgres.externalUrl` that contains `@ : / ? #` or a space must be
  percent-encoded (`@` as `%40`): the Postgres driver now ends the
  password at the first `@`, as libpq does.
- Helm production installs must set `nats.auth.token` (letters, digits
  and `. _ ~ -` only; `openssl rand -hex 32` works). An install with
  `nats.replicas` above 1 has to recreate the NATS StatefulSet once (see
  the README's Helm section).
- Two schema migrations (000027, 000028) apply when the workers start.
- The Claude Code plugin needs Node 22 or newer. Marketplace installs do
  not update themselves: run
  `claude plugin update flightdeck@flightdeck-plugins` after upgrading
  the server.

### Security

- **Dashboard image: Alpine packages are patched at build time.** The
  image's nginx base is pinned by digest, which also froze its Alpine
  packages, so `brotli-libs` 1.2.0 (CVE-2026-111497, an out-of-bounds
  write in the decoder) would have shipped. The image now upgrades its
  Alpine packages when it is built.
- **Revoking an access token takes effect immediately.** Both services
  cache successful token validations for up to 60 seconds, and deleting
  a token's row did not clear those caches, so a revoked token stayed
  usable for up to a minute on any replica that had cached it. A new
  trigger (migration 000028) announces each deleted token on a Postgres
  NOTIFY channel; the ingestion API and the query API drop the cached
  entry as soon as it arrives, and clear their whole cache whenever
  their listener reconnects. Reported privately by an external
  researcher.

### Added

- **Workers: the metrics counters are served over HTTP.** Each worker
  serves `dropped_events_total`, `sessions_closed_total` and
  `sessions_revived_total` at `GET /metrics` on port 9102
  (`FLIGHTDECK_METRICS_PORT`; `0` turns it off) in the Prometheus text
  format. The Helm chart exposes the port and uses it as the workers'
  readiness probe (`workers.metricsPort`).
- **Sensor: mcp 2.x is supported alongside 1.x.** The `mcp` extra
  allows `mcp>=1.28,<3`. On mcp 2.x the sensor captures the server
  fingerprint from `ClientSession.adopt`, which every handshake reaches
  (`initialize()`, `Client(mode="auto")`'s `server/discover` probe, an
  adopted discover result), and stamps the transport and server URL onto
  sessions the high-level `mcp.Client` builds. MCP policy enforcement,
  `mcp_server_attached` and per-call `server_name` work on both lines.
  MCP results are stored under the protocol's JSON names on both lines
  (on 1.x the only visible change is `meta` becoming `_meta`), and the
  JSON-RPC request-timeout code `-32001` classifies as `timeout`. The
  playground reference servers run on both lines.
- **Sensor: litellm streams are metered.** `litellm.completion(stream=True)`
  and `litellm.acompletion(stream=True)` go through the same stream guard
  as the SDKs (in-stream usage, `payload.streaming`, cache breakdown),
  sync and async, and return the sensor's guard rather than litellm's
  `CustomStreamWrapper`; iteration (`for` / `async for`) is unchanged,
  and the usage chunk the sensor asks litellm for is kept from a caller
  who did not ask for it; with `capture_prompts` on, a streamed call
  stores the response litellm's `stream_chunk_builder` assembles (the
  assistant message, `model`, `usage`), falling back to an id / model /
  finish-reason / text summary only when the builder cannot be used.
  The `litellm` extra requires `litellm>=1.83.0` (1.82.7 and 1.82.8 were
  compromised builds). `litellm.text_completion` and `litellm.responses`
  are not patched: `text_completion` on an OpenAI chat model is reported
  by the OpenAI interceptor, `responses` on a provider without a native
  Responses API is reported once as a chat call (litellm bridges it
  through `completion`), and litellm's own httpx routes of either are
  unobserved.
- **Sensor: the Anthropic raw view and streaming view are metered, and
  every Anthropic `post_call` records its platform.**
  `messages.with_raw_response.create` is metered like a plain call;
  `messages.with_streaming_response.create` is metered when you call
  `parse()` (`await parse()` on the async client), the sensor never reads
  the body itself, and `create(stream=True)` through either view is
  metered as the parsed stream is iterated. `messages.parse` (structured
  output) is intercepted on the top-level and beta resources. Every
  Anthropic `post_call` carries `provider_metadata.platform`
  (`anthropic`, `bedrock`, `bedrock-mantle`, `aws`, `vertex`,
  `google-cloud`, `foundry`, or the host of a gateway the SDK was pointed
  at). `wrap()` accepts any `anthropic` client class. With
  `capture_prompts=True`, prompts sent through the cloud clients
  (Bedrock, Vertex, Google Cloud, Foundry, AWS, Mantle) now
  reach the control plane like any other captured prompt.
- **Sensor: OpenAI structured outputs and the Responses raw-response
  path are metered.** `chat.completions.parse()` and `responses.parse()`
  go through the same intercept as `create()`, as do
  `responses.with_raw_response.create()` / `.parse()` and
  `chat.completions.with_raw_response.parse()`; previously those calls
  bypassed the sensor. A `chat.completions.parse()` call the provider
  answered and billed but the SDK could not parse
  (`LengthFinishReasonError`: `max_tokens` too small for the schema)
  lands as a `post_call` with the billed usage followed by an
  `llm_error`. Not covered: the `.stream()` helpers and
  `with_streaming_response` on either resource.
- **Sensor: Responses tool calls emit `tool_call` events.** Each output
  item that is a tool call lands as one `tool_call`: function, MCP and
  custom tool calls under the tool's own name, hosted tools (web search,
  file search, code interpreter, image generation, computer use, shells,
  apply-patch, tool search) under the item type, such as
  `web_search_call`. The input is captured only with `capture_prompts`
  on; tool results are never captured as input.
- **Sensor: OpenAI prompt-cache reads and writes land in the token
  fields.** The `cached_tokens` usage detail is recorded as
  `tokens_cache_read` and the `cache_write_tokens` detail as
  `tokens_cache_creation` on direct and streamed chat and Responses
  calls, so both show in the token fields and in `estimated_cost`.
- **Plugin: failed tool calls are reported.** `PostToolUseFailure`
  produces a `tool_call` (or `mcp_tool_call`) for every tool, not only
  MCP tools, with a structured `error` block, after the same transcript
  flush as a successful call: a failed `Bash` command or a `Read` on a
  missing file shows up in the session instead of vanishing. The error
  text is content and ships only when both capture knobs are on; the
  workers service redacts it when the session's stored capture posture
  is off. Today a plugin tool failure shows in the unscoped `/v1/events`
  `error_type` facet and the Investigate status chip; the session
  drawer's error indicator, the `tool_call` rows, the session
  `error_types[]` aggregate and the agent `errors` count do not include
  it yet (README Roadmap). Tool failures land under `error_type=other`,
  the bucket the sensor's unclassified LLM errors use.
- **Plugin: tool events carry Claude Code's `tool_use_id` and measured
  `duration_ms`.** MCP tool events pass through the server identity
  Claude Code reports (`mcp_server {name, source}`, 2.1.274 and later)
  when the hook carried it, and the workers service stores
  `tool_use_id`, `mcp_server` and `end_reason` in `events.payload`.
  Ingestion rejects a non-string `tool_use_id` or `end_reason` and a
  non-object `mcp_server`.
- **Plugin: the session context says what kind of run it is.** The
  native Claude Code session id, the version read from the transcript,
  how the session started (`session_source`: `startup`, `resume`,
  `clear`, `compact` among the known values), the entrypoint (`cli`,
  `sdk-cli`), whether a human is attending, and nested-session, cloud
  and CI markers, each bounded to 64 characters and passed through as
  sent. `session_end` carries Claude Code's own exit reason as
  `end_reason` next to `close_reason`.

### Fixed

- **Workers: an event and its captured content are written together.**
  The event row (with `has_content` true) and its `event_content` row
  were written by two separate statements, so for a moment the API could
  report content that `GET /v1/events/:id/content` answered with 404, and
  a content row the database rejected left the event claiming content
  forever. Both rows now go in one transaction; content that cannot be
  stored is dropped and the event is stored with `has_content` false.
- **Dashboard: live token and error counts were double-counted for an
  agent shown in two places.** Each mounted summary hook applied every
  WebSocket event to the shared summary cache, so with the Agents table
  and the per-agent modal both showing an agent, each event was counted
  twice. The cache now applies each event once through a single
  subscription.
- **Dashboard: long event-type labels spilled out of their Live Feed
  pill.** Labels such as "MCP PROMPT FETCHED" wrapped onto a second line
  below the fixed-height pill. They now stay on one line and end in an
  ellipsis when the Type column is narrow, with the full label on hover.
- **Claude Code plugin: an outage at session start silently turned off
  prompt capture for the whole session.** The plugin marked
  `session_start` as sent even when ingestion was unreachable or
  rejected it, so it was never re-sent; the server then created the
  session from a later event without knowing its capture posture, and
  dropped every prompt and tool body. The plugin now marks
  `session_start` sent only once the server accepts it, so the next hook
  re-sends it and the session's capture posture is filled in.
- **Dashboard: Fleet sidebar rows for coding agents hid the agent
  name.** The logo, both pills and the session count did not fit the
  default 240 px sidebar, so the name was squeezed to zero width and
  the pills ran under the row's stop-all and directives buttons. The
  row's label now wraps its trailing pills to a second line instead.
- **Dashboard: every page requested `/v1/agents//summary`.** The
  per-agent modal stays mounted while closed and asked for a summary
  with an empty agent id, which logged a 404 on each page load. An
  empty id now fetches nothing.
- **Helm: the bundled NATS replicas did not form a cluster.** The chart
  ran three NATS servers with no routes between them, so an event
  published on one server never reached a worker connected to another.
  With more than one replica the servers now cluster over `clusterPort`
  (6222), start in parallel, and use JetStream-aware health checks.
  Clients connect through a new `<release>-flightdeck-nats-client`
  Service that lists only ready servers, and the NetworkPolicy admits
  only NATS peers to the cluster port.
- **Production compose: ingestion and workers could not authenticate to
  the bus.** The overlay put the token in the URL's password slot
  (`nats://:<token>@nats:4222`), which the token-protected server
  rejects, so both services exited at start. The URL is now
  `nats://<token>@nats:4222`.
- **MCP policy: a deny could be stepped around by renaming the server.**
  Entries were looked up by a fingerprint of (URL, name), so a server
  that reported a different name, or none (mcp 2.x servers may omit
  their `server_info`), missed the entry for its URL and fell to the
  mode default; in blocklist mode that allowed it. The sensor, the
  Claude Code plugin and `GET /v1/mcp-policies/resolve` now match
  entries on the canonical server URL alone, as the policy model always
  described, and when a scope has several entries for one URL the most
  restrictive wins. Stored fingerprints are unchanged, so older sensors
  and plugins keep working against an upgraded server. `server_name` is
  now optional on the resolve endpoint.
- **Sensor: a LangGraph node that declares `config` failed once
  patched.** LangGraph injects `config`, `runtime`, `store` and `writer`
  only into nodes whose signature names them; the sensor's node wrapper
  hid the signature, so such a node raised a missing-argument
  `TypeError`. The wrapper now keeps it. A node that is an instance with
  `async def __call__` is now awaited (it returned an un-awaited
  coroutine once patched), and an unnamed callable-instance node keeps
  the class name LangGraph gives it.
- **Sensor: sub-agent messages holding LangChain message objects were
  dropped.** With `capture_prompts` on, a `MessagesState` body (and any
  framework state with pydantic models, dataclasses, sets or dates)
  could not be JSON-encoded and no child session carried a message. The
  body is now converted to its JSON form.
- **Sensor: current anthropic 2.x and openai 3.x releases were
  mis-metered in places.** The sensor's extras never capped either SDK,
  so a fresh install already gets them. On anthropic 2.x an async
  client's `with_raw_response` call was metered with the pre-call
  estimate instead of the provider's usage, and `create(stream=True)`
  through a raw view was not handed to the stream guard; both are
  metered as on 0.x. On openai 3.x a content-filtered `parse()` filed two
  `llm_error` events for one failure and its `post_call` lost the request
  id; it files one, with the request id. A connection that drops
  mid-stream on either SDK (whose transport is `httpx2`) is reported as a
  failed stream. A billed `parse()` failure now carries the response's
  request id on every SDK.
- **Sensor: calls through the Anthropic cloud clients landed no events.**
  `AnthropicBedrock`, `AnthropicVertex`, `AnthropicBedrockMantle`,
  `AnthropicFoundry`, `AnthropicAWS` and their async forms were never
  intercepted by `patch()`. They are now metered like `Anthropic` /
  `AsyncAnthropic`, including clients built before `patch()` ran (a
  `with_raw_response` / `with_streaming_response` view first touched
  before `patch()` stays unmetered).
- **Sensor: the pre-call estimate for a Responses request was a fixed 2
  tokens.** The estimator now counts the request's `input` and
  `instructions` (and an embeddings request's `input`), so `pre_call`
  carries a real estimate on every OpenAI call path.
- **Sensor: the request id was missing from `post_call` on the parsed
  path.** `provider_metadata.request_id` is now read from the id the SDK
  stamps on every parsed object, not only from raw-response headers.
- **Sensor: an inline image or file body was counted as text in the
  pre-call estimate.** A base64 data URL or a `file_data` body now counts
  as 1,000 tokens instead of its bytes, so a multi-megabyte image no
  longer estimates as hundreds of thousands of tokens; pre-call policy
  outcomes for such requests change accordingly.
- **Worker: a short-lived session could be left unclosed.** The worker
  pool processes one session's events concurrently, so a `session_end`
  published within tens of milliseconds of its `session_start` could be
  handled first, be mistaken for an orphan, and then fail the event
  insert on the `sessions` foreign key three times before NATS gave up
  on it. The session was never closed: it aged to stale and lost, and
  only the orphan-timeout reaper closed it, a day later by default. The
  worker now asks NATS to redeliver such a `session_end` after one second
  and again after two, holding no goroutine, and acknowledges a true
  orphan once, without an insert attempt.
- **Worker: a re-attached session could be closed by its previous run's
  `session_end`.** When a run ended and the same `session_id` started
  again before that end had been processed, the end closed the new run
  and the new run's first calls lost their tokens; a `session_start`
  processed after its own `session_end` could likewise revive a finished
  session. A session's start and end are now ordered by their NATS stream
  sequence (two nullable columns on `sessions`, migration 000027), and
  the ingestion API stamps a re-attaching start's sequence on the row as
  soon as it has published it. The worker forgets stored sequences from a
  previous incarnation of the NATS stream when it starts.
- **API: `GET /v1/sessions/:id` returned `events: null` for a session
  whose event rows had not landed yet.** The field is now always an
  array.
- **Sensor: streamed calls recorded the estimate and zero output tokens.**
  A streamed `post_call` carried the pre-call estimate as `tokens_input`
  and `tokens_output = 0` because the sensor read usage from the stream
  object, which has none. Usage now comes from the stream's own events
  (`message_start` / `message_delta` for Anthropic, the final usage chunk
  for OpenAI chat, `response.completed` for Responses), so token budgets
  and `estimated_cost` include streamed output.
- **Sensor: streams used without a `with` block raised under `patch()`.**
  `stream.text_stream`, iterating without a `with` block and `async for`
  all work; a plain loop left with `break` is reported at the next LLM
  call the sensor intercepts after the stream object is collected, or
  when the session ends. Every `create(stream=True)` is metered as a
  stream and sends its request at the call, as the SDK does (Anthropic
  messages and OpenAI Responses used to take the non-stream path, and
  OpenAI chat used to open on first use). Under `patch()` those calls
  return the sensor's stream guard rather than the SDK `Stream`
  (`anthropic.Stream`, `openai.Stream`), so `isinstance` checks against
  those classes no longer match; iteration, `close()` and `with` behave as
  before. The usage chunk the sensor asks OpenAI for (empty `choices`) is
  dropped before it reaches a caller who did not ask for it, so the usual
  loop body keeps working.
- **Sensor: stream outcomes.** The streaming sub-object reports
  `final_outcome="aborted"` when a caller leaves a stream early, and a
  mid-stream failure's `llm_error` carries the chunks and tokens delivered
  before it. Those tokens count against the sensor's local session budget;
  server-side totals and the cost metric do not include them. With
  `capture_prompts` on, an early exit from the `messages.stream()` helper
  stores the accumulated snapshot as it stands instead of reading the rest
  of the stream. Stopping at the event that ends the response (Anthropic's
  `message_stop`, OpenAI's usage chunk, a Responses `response.completed`)
  counts as completed; a cancellation, interrupt, the sensor's own policy
  exception or the caller's own exception leaving a `with` block is the
  caller leaving (completed if the response had been read in full, else
  aborted), not an `llm_error`, unless the response was still incomplete
  and the exception is one the error classifier knows (such as the builtin
  `TimeoutError`) or a transport error (`httpx` and friends, a connection
  reset), whoever raised it;
  a stream still open when the session ends is reported before the session
  closes; and an aborted stream's `latency_ms` runs to its last chunk.
- **Sensor: Anthropic billing and gateway failures were misclassified.**
  A 504 was filed as `api_error` (the SDK wraps it in
  `InternalServerError`) and is now `timeout`; a 402 `billing_error` was
  `api_error` and is now `quota_exceeded`; the organisation spend cap (a
  429 whose message names the spend limit) and a per-user spend limit or
  exhausted credit balance (a 400) were `rate_limit` and
  `invalid_request` and are now `quota_exceeded`, so they read as
  terminal rather than retryable; the message match is limited to
  Anthropic and to those phrases, so a per-minute quota 429 elsewhere
  stays a retryable `rate_limit`. Every `llm_error` now names the adapter
  that produced it in `error.provider` (`anthropic`, `openai`,
  `litellm`); a transport or builtin error raised inside an intercepted
  call used to report `unknown`.
- **Sensor: a refused or cut-off response counted as a success.** A
  response the provider answered with 200 but did not complete (an
  Anthropic `stop_reason` `refusal` or `model_context_window_exceeded`,
  an OpenAI chat or litellm `finish_reason` `content_filter`, an OpenAI
  structured-output refusal, a Responses call left `incomplete` by the
  content filter) landed as a plain `post_call`; it now also lands an
  `llm_error` (`content_filter` / `context_overflow`, `http_status` 200,
  the stop reason as `provider_error_code`, the response's request id,
  terminal, `originating_event_id` pointing at the `post_call`) beside
  the `post_call`, which keeps the billed usage. A truncated response
  (`max_tokens`, `length`, `max_output_tokens`) is still a success. Such
  calls now count in the per-agent error count and mark the session as
  having a terminal error.
- **Sensor: the pre-call estimate silently degraded for requests without
  a model.** The estimator counted those against the retired
  `claude-sonnet-4-20250514`, which the `count_tokens` endpoint answers
  with 404, so every such estimate fell back to the character heuristic.
  The default model is now `claude-sonnet-4-6`.
- **Plugin: MCP policy decisions were never applied.** `PreToolUse`
  answered with the legacy top-level `decision` field, which Claude Code
  2.1 rejects; the hook now writes
  `hookSpecificOutput.permissionDecision` (`allow` / `ask` / `deny`) with
  a reason. Verified against Claude Code 2.1.302: a flavor deny entry
  refuses the `mcp__<server>__<tool>` call and the model sees the reason.
- **Plugin: enforcement disarmed after the first turn.** The `Stop` hook
  deleted the per-session policy cache, so every later tool call in the
  same session fell through to fail-open. The cache now lives until
  `SessionEnd`.
- **Plugin: `policy_mcp_warn` / `policy_mcp_block` events were dropped.**
  The payload lacked the `policy_decision` block the ingestion API
  requires, so every one was rejected with 400 and the dashboard never
  saw a plugin-side block. The block is attached and a contract test pins
  the ingestion-required fields.
- **Plugin: policy fetched for the wrong flavor.** `SessionStart` asked
  for the `AGENT_FLAVOR` policy while stamping `claude-code` on its own
  events; it now fetches the policy for the flavor it reports.
- **Plugin packaging.** The skill now lives at
  `skills/flightdeck/SKILL.md` (Claude Code never loaded the flat file)
  and describes what the plugin really captures; hook commands quote
  `${CLAUDE_PLUGIN_ROOT}` so a plugin path with spaces works; the
  manifest declares `engines.node >= 22`, homepage, repository and
  license.
- **Sensor: `mcp` 2.x silently disabled MCP observation.** When an
  installed `mcp` cannot be imported the sensor logs a WARNING instead of
  a debug line, and the MCP interceptor test module fails instead of
  skipping. (mcp 2.x itself is supported; see Added.)
- **Sensor: sub-agent content was dropped server-side.** Child
  `session_start` events (CrewAI, LangGraph) did not carry the
  `capture_prompts` flag, so the server stored the child session as
  not capturing and discarded the parent's incoming message and the
  child's reply even when the parent captured. The child now inherits
  the parent's posture.
- **Sensor: server-issued `policy_warn` events were rejected.** The warn
  directive handler built the event without the `policy_decision` block,
  so ingestion answered 400 and the warning never reached the dashboard.
  Warn (and degrade) events now carry the block, naming `server` as the
  policy when the sensor never fetched the policy row.
- **Analytics API.** Sub-agent metrics grouped by `framework` returned
  500 (the dimension's lateral join was missing from that query path);
  `parent_to_first_child_latency_ms` returned 500 whenever a bucket held
  a childless session (NULL average); and the previous-period
  comparison query failed on most metric / dimension pairs and silently
  reported a 0% change. The previous-period total now runs the same
  series query over the preceding window.
- **Pricing table refreshed** for the Claude 5 family, GPT-6 / GPT-5.x
  and Gemini 4 / 3.x list prices, with retired ids kept and annotated;
  Claude Opus 4 corrected to $15 / $75.
- **Sensor: a litellm call through the OpenAI SDK was counted twice.**
  litellm serves its OpenAI route through the OpenAI SDK, whose
  `chat.completions` the sensor also patches, so one call was reported by
  both the litellm wrapper and the OpenAI interceptor. The litellm wrapper
  now marks its call as in flight and the SDK interceptors pass a marked
  call through, so it lands once: one `pre_call`, one policy check, one
  `post_call`.
- **Plugin: `latency_ms` on tool calls was the hook's own run time, not
  the tool's.** Tool events now report the tool's execution time as
  Claude Code measures it (`duration_ms`), and null on Claude Code
  versions that do not report it.
- **Plugin: `session_end` was lost when the server was slow.** Claude
  Code gives `SessionEnd` hooks 1.5 seconds in total; the hook's
  transcript flush plus the `session_end` POST took 2.5 seconds against
  a server answering in 700 ms and was cut off. The hook now hands the
  network work to a detached worker process and waits up to 0.8 s for
  it, so a local stack still receives the events before Claude Code
  exits while a slow server no longer holds the hook past its budget;
  the worker stops an unflushed backlog after 20 s and logs failed POSTs
  to an owner-only, size-capped file under the plugin's temp directory.
- **Plugin: MCP servers bundled with other plugins were misattributed.**
  A tool named `mcp__plugin_<plugin>_<server>__<tool>` was reported under
  the flattened `plugin_<plugin>_<server>` string. It is now reported
  under Claude Code's `plugin:<plugin>:<server>` key, taken from the
  hook's `mcp_server` field or rebuilt from the name on older Claude
  Code versions. Rows stored before this release keep the flattened key,
  so one such server reads as two values in the per-session MCP-server
  facet across the upgrade.
- **Plugin: hooks could be inert on Windows and behind a symlinked
  plugin directory.** The script's entry check compared its own path to
  the invoked path as plain strings, which fails when Claude Code
  expands `${CLAUDE_PLUGIN_ROOT}` with forward slashes or a differently
  cased drive letter, or when the plugin directory is a symlink; both
  sides are now resolved through realpath and compared case-insensitively
  on Windows.
- **Plugin: a git remote given as a Windows file path yielded no
  repository name.** Both path separators are now accepted.
- **Plugin: `CLAUDE_CODE_SESSION_ID` was ignored.** The variable Claude
  Code exports to hook processes now keys the per-session marker when a
  hook payload carries no `session_id`; `CLAUDE_SESSION_ID` remains the
  explicit override of the Flightdeck session id.
- **Plugin: a server URL with credentials leaked them into log lines.**
  Credentials in `FLIGHTDECK_SERVER` are stripped before use (fetch
  refuses them anyway) and redacted from every logged URL; the bearer
  token is the one credential the plugin uses.

### Changed

- **Releases: one version source and a release that goes through a PR.**
  The root `VERSION` file holds the release version, and
  `scripts/version.py` writes it into every file that carries it (sensor,
  plugin, marketplace pin, Helm chart and image tag, README, Swagger); CI
  and the release workflow fail if any of them differs. `make
  release-prep VERSION=vX.Y.Z` opens the release PR with the bump and a
  dated CHANGELOG section, and `make release-tag VERSION=vX.Y.Z` tags the
  merged commit; the old script committed the bump straight to `main`.
  The two services' Swagger versions, stuck at 0.5.1 and 0.1.0, now follow
  the release. RELEASING.md describes the flow and keeps the playground
  out of the gate (it calls the paid provider APIs).
- **Swagger generation is pinned.** ingestion's and api's `go.mod` pin
  their Swagger generator as a tool (`go tool swag`), so `make -C ingestion
  build` regenerates the same OpenAPI 3.1 spec that is committed instead of
  overwriting it as Swagger 2.0 with whatever `swag` was on `PATH`.
- **Sensor: Python 3.11 to 3.14.** The sensor supports Python 3.11, 3.12,
  3.13 and 3.14 (it was 3.10 to 3.13); CI tests all four. On 3.14 the
  CrewAI integration is not installed in development and CI, because
  CrewAI does not support 3.14 yet. Dependency floors rise to
  `pydantic>=2.10,<3` and, for the `mcp` extra, `mcp>=1.28` (the lowest
  release CrewAI accepts). CI installs the sensor's dependencies from a
  lockfile, `sensor/uv.lock`, which takes releases at least 14 days old
  (anthropic at least a day old, so the newest-SDK lane can test its new
  majors); Dependabot proposes updates to it. The sensor's error, stream-outcome,
  abort-reason and provider enums are `StrEnum`s, so `str()` of a member
  gives its plain value.
- **CI and release pipeline.**
  - **Actions:** every GitHub Action in the CI and release workflows is
    on its current major, pinned by commit SHA (checkout 7, setup-python
    7, setup-node 7, setup-go 7, upload-artifact 7, build-push-action 7,
    setup-buildx-action 4, login-action 4, setup-helm 5,
    action-gh-release 3).
  - **Runners:** jobs run on `ubuntu-24.04` instead of the moving
    `ubuntu-latest`.
  - **Image scan:** a release now builds and scans the four Docker
    images with Trivy before anything is published. It stops on a fixable
    HIGH or CRITICAL vulnerability or an end-of-life base image, so a
    failed scan publishes nothing to PyPI or Docker Hub.
  - **Release gate:** `make test` now runs the dashboard's unit tests,
    `make lint` runs its ESLint and type-check, and the release script
    runs both.
  - **Dependabot:** proposes weekly updates for GitHub Actions, the
    Dockerfiles, the Compose files, the Go modules, the dashboard's npm
    packages and the sensor's Python dependencies. A release must be 14
    days old before Dependabot proposes it; security updates are not
    held back.
- **nginx 1.30.** The dashboard image is now built on
  `nginx:1.30.6-alpine`, pinned by its multi-arch digest, and the
  Compose edge proxy runs `nginx:1.30-alpine`. Both used 1.25, a branch
  that stopped receiving security fixes in 2024. nginx 1.30 keeps idle
  connections to the backends open by default, so the edge proxy's
  upstreams now close them after 50 seconds, before ingestion's
  60-second idle timeout can close one under a request (which would
  answer that request with a 502). The image still passes the production
  smoke: `runtime-config.json` is never cached, hashed assets carry one
  immutable `Cache-Control`, and nginx runs as UID 101.
- **The dashboard no longer sets state synchronously inside effects.**
  A shared `useKeyedFetch` hook derives loading and error state from
  the request key and writes state only when a request settles; the
  agent events and runs lists, analytics, search, session detail and
  historical events hooks use it, and the agent summary cache is read
  through `useSyncExternalStore`. The drawers, the policy and settings
  pages, the events page, the directives and audit views and the
  command palette follow the same pattern: derived values are
  computed during render, and resets on a changed input happen during
  render instead of in an effect. `react-hooks/set-state-in-effect` is
  an error again. Fixed along the way:
  - The embeddings viewer shows "content not captured" when the content
    request comes back empty, instead of "Loading…" forever.
  - The MCP servers panel no longer sticks on "loading" when its lookups
    are restarted.
  - A failed quick-start template load retries when the popover is
    reopened.
  - Switching straight from one agent's swimlane to another's no longer
    shows the first agent's events while the second loads.
- **Dashboard lint and types:** ESLint 10 with
  `eslint-plugin-react-hooks` 7 and TypeScript 6 (the deprecated
  `baseUrl` is gone; target and lib move to ES2022). The new hook rules'
  findings are fixed (chart tick components moved out of render, a
  `useNow` clock instead of `Date.now()` during render, a WebSocket
  reconnect loop that also cancels a pending reconnect on unmount).
- **Dashboard runs on React 19.** React and React DOM 19.3, React
  Testing Library 16 (with `@testing-library/dom` 10) and jest-dom 7,
  zustand 5, lucide-react 1.54, and `motion` 14 in place of
  `framer-motion` 11 (imports move to `motion/react`).
- **Dashboard dependencies:** `react-router` 8 replaces
  `react-router-dom` 6 (fixes its open-redirect and error-deserialisation
  advisories); the dashboard is on Radix Dialog 1.2, Select 2.3, Tabs 1.1
  and Tooltip 1.3 and recharts 3.10; and the two Geist variable fonts are vendored under
  `dashboard/src/assets/fonts/geist` with their OFL license instead of
  coming from the `geist` package, which pulled Next.js and sharp (and
  their critical and high advisories) into the dependency tree. `npm audit
  --omit=dev` reports no findings.
- **Dashboard toolchain:** Node 24 (production image builder, dev
  compose, CI), Vite 8 with `@vitejs/plugin-react` 6, Vitest 5, jsdom 30
  and Playwright 1.64. The Vite configs use `import.meta.dirname` and drop
  the `esbuild.target` option Vite 8 ignores. CI runs the plugin's tests
  on Node 22 (its minimum) and Node 24.
- **Go toolchain:** the services build with Go 1.27.3 on an Alpine 3.24
  runtime; pgx 5.11.0, golang-migrate 4.20.1 and golang.org/x/text
  0.43.0 (the query API reached two x/text advisories, GO-2026-6629 and
  GO-2026-5970, through pgx). CI lints with golangci-lint v2.14.0 and
  runs `govulncheck` on every Go module. **Upgrade note:** pgx 5.11
  reads a `postgres://` URL the way libpq does and ends the
  `user:password` part at the first `@`, so a reserved character
  (`@ : / ? #`, space) in a `FLIGHTDECK_POSTGRES_URL` or
  `postgres.externalUrl` password must be percent-encoded (`@` as
  `%40`). The Helm chart now encodes the bundled-Postgres user and
  password itself.
- **Workers exit when their consumer cannot start.** A worker whose
  stream creation or subscription failed logged the error and stayed
  up consuming nothing; it now exits so its supervisor restarts it.
- **Helm: production installs require `nats.auth.token`.** The event
  bus now requires a client token, as the production compose file
  already does; a production render without it fails with an
  actionable message. The token may contain only letters, digits and
  `. _ ~ -` (it is placed in NATS URLs), and with more than one replica
  the cluster routes authenticate with it too. **Upgrade note:** add
  `--set nats.auth.token=<strong-random-token>` to `helm upgrade`. With
  `nats.replicas` above 1 (the default is 3), first scale ingestion to
  zero, let the workers drain, and run
  `kubectl delete statefulset <release>-flightdeck-nats` (the data
  volumes stay): the pod start policy cannot change in place, and the
  clustered servers discard the old per-server streams, so events still
  on the bus are dropped. A one-replica install upgrades in place.
- **Data plane:** Helm pins `postgres:16.15-alpine` and
  `nats:2.14.3-alpine`; compose runs `nats:2.14-alpine`; ingestion and
  workers use nats.go 1.54. CI runs the integration suite on Postgres 18
  as well as 16.
- **CI: the SDK-majors lane tests mcp 2.x**; the framework lane stays on
  mcp 1.x, where CrewAI and langchain-mcp-adapters pin it.
- **Sensor dev dependencies move to LangChain 1.x, LangGraph 1.x and
  langchain-mcp-adapters 0.3**, so the framework CI lane tests the
  current releases (it now resolves anthropic 1.x). Playgrounds 04, 23
  and 24 use the 1.x APIs (a `ToolNode` inside a graph, a hand-built
  LangGraph loop, LangChain's `create_agent`); the LlamaIndex
  playgrounds skip the Anthropic LLM on anthropic 1.x with
  llama-index-llms-anthropic 0.12.3 or older, which is incompatible
  upstream. The integration
  Makefile targets pass `-p no:respx`.
- **CI: the sensor's unit suite also runs against the newest SDK
  majors.** A second lane installs the sensor with the newest anthropic
  and openai releases and no framework packages (which pin the SDKs
  lower); the sensor gains a `test` extra for it. Unit tests now refuse
  any connection that leaves the machine.
- **Sensor: the `anthropic` floor rises from 0.20 to 0.86**, the lowest release with the resource layout the patch imports; an older SDK is reported with a warning at import and its calls are not metered.
- **Sensor: three more OpenAI exceptions are classified, and a billed
  call that fails for the caller is reported as both events.**
  `OAuthError` lands as `authentication`. `LengthFinishReasonError` and
  `ContentFilterFinishReasonError`, raised by `chat.completions.parse()`
  after the provider answered with HTTP 200, land as `invalid_request`
  (`provider_error_code` `length`: `max_tokens` too small for the
  schema) and `content_filter`, with `http_status` 200 and `terminal`;
  `OAuthError` previously fell through to `other`, and the two
  finish-reason errors were never seen before `parse()` was metered.
  Every parse failure after a billed response also emits the `post_call`
  with the billed usage before the `llm_error`, on the direct and the
  raw-response path, so the tokens reach session totals and analytics;
  a raw-response parse that fails for any reason is reported the same
  way instead of as a success-looking `post_call` of estimated tokens.
- **Analytics: `estimated_cost` for OpenAI sessions with prompt-cache
  reads shifts on upgrade.** Those reads now reach the cache term of the
  cost formula, which applies the uniform 0.10x read ratio; OpenAI's
  cached-input rate is model-dependent (0.50x to 0.05x of the input rate
  in `pricing.yaml`), so such estimates can be off in either direction
  until per-model cache ratios land (Roadmap: token and cost model).
  OpenAI cache writes are priced at the same uniform 1.25x write ratio.
- **Plugin: the MCP policy gate resolves the server from the hook's
  `mcp_server.name` first**, then the parsed tool-name segment, and
  looks the `.mcp.json` fingerprint up by the resolved key or by the
  literal segment, so a project server declared under a `plugin_`-prefixed
  name is gated instead of falling through open.
- **Worker: failed processing attempts are redelivered after a growing
  delay** (one second times the deliveries so far, within the
  three-delivery budget) instead of immediately, so a transient database
  error no longer spends the whole budget within milliseconds.
- **Docs match the code.** ARCHITECTURE.md now describes the repository
  tree, the `sessions` / `agents` / `directives` / `custom_directives` /
  `token_policies` DDL, every migration, plugin session identity
  (one random id per Claude Code invocation), the MCP enforcement contract,
  NATS subjects and authentication, service environment variable names,
  the framework coverage caveats (langchain-openai 1.x, gateway
  attribution) and the workers' `/metrics` endpoint. README gains a Roadmap section (replacing "Coming soon"), the
  plugin README documents identity, enforcement and updating, METHODOLOGY
  records the severity scale, and DECISIONS.md records D164 onward.
- **Repository hygiene.** Retired known-issue identifiers and decision
  pointers in source, CI and Helm comments; `sensor/.venv` is no longer
  tracked; test files and functions no longer carry decision numbers.
- **New worker setting `FLIGHTDECK_RECONCILER_INTERVAL_SECS`.** The
  seconds between reconciler passes (stale and lost transitions, the
  orphan reaper); default 60, as before, and at most 3600. The dev
  compose override sets 5 so the four integration tests that wait for
  a reconciler tick finish in seconds instead of idling for about five
  minutes per run.
- **`make test-integration` runs in two phases.** A parallel phase under
  pytest-xdist (four workers by default, `INTEGRATION_WORKERS`) for
  every test that keeps to its own flavors and session ids, then the
  tests marked `exclusive` one at a time; the suite takes about four
  minutes end to end instead of nine and a half. Tests were made
  isolation-safe for it and four duplicate tests were removed. The CI
  integration and E2E jobs no longer wait for the unit jobs.

## v0.5.3 — 2026-08-30

Security release. Remediates the findings of a local SAST + DAST
security assessment across all components: server-side capture-posture
enforcement, sensor egress validation, NATS hardening, dashboard token
handling, and several worker/API hardening fixes. Ships one schema
migration (000026, `sessions.capture_prompts`); migrations run
automatically when workers start. **Upgrade note:** production Helm
renders now fail closed unless `api.auth.jwtSecret` is set and
`api.corsOrigin` is non-wildcard, and the production compose overlay
requires `FLIGHTDECK_NATS_TOKEN` — set these before upgrading.

### Security

- **Capture posture is now server-authoritative.** A new
  `sessions.capture_prompts` column is set write-once from the
  authenticated `session_start`; the worker gates both content sinks
  (the `event_content` table and the inline MCP projection into
  `events.payload`) on the stored value, not the per-event
  `has_content` flag. Fail-safe: unknown/false drops content and
  forces `has_content=false`. Closes a bypass where a forged bus
  message could store prompt content for a capture-off session.
- **Sensor validates the control-plane egress URL.** Scheme
  allowlist; `https` required for non-local hosts unless
  `allow_insecure_transport`; warns when `FLIGHTDECK_SERVER`
  overrides an explicitly configured server. Blocks token/content
  exfiltration to an arbitrary host.
- **NATS hardening.** Dev compose binds postgres/NATS to
  `127.0.0.1`; the production overlay requires
  `FLIGHTDECK_NATS_TOKEN` (`--auth` plus authenticated client URLs,
  fail-closed); the Helm chart gains NetworkPolicies restricting
  postgres/NATS ingress to app pods.
- **Dashboard bearer token is memory-only** (no `localStorage`),
  removing the XSS-exfiltration-across-reloads + wildcard-CORS
  replay chain. Dashboard CSP `connect-src` scoped to `'self'`.
- **Helm fail-closed production guards** for `api.auth.jwtSecret`
  and non-wildcard `api.corsOrigin` when `env=production`; CI
  renders a complete valid production config and asserts each guard
  fires with an actionable message, plus that both security
  NetworkPolicies render.
- `DELETE /v1/directives/custom` is mounted only when
  `ENVIRONMENT=dev` — 404 in production.
- The ingestion rate limiter keys on the SHA-256 of the bearer
  token instead of the raw secret.
- `pg_notify($1, $2)` replaces string-built `NOTIFY`; the worker
  gains a per-message `recover()` barrier so one poison message
  cannot crash the pool; `PolicyEvaluator` maps are evicted on
  `session_end` (memory-exhaustion DoS).
- `@remix-run/router` bumped past the open-redirect advisory
  GHSA-2j2x-hqr9-3h42.

### Fixed

- **The Claude Code plugin declares `capture_prompts` on
  `session_start`.** The plugin defaults capture on and emits
  captured content, but its `session_start` payloads did not declare
  `capture_prompts`; under the new server-authoritative gate the
  worker would have treated those sessions as capture-off and
  dropped the plugin's content. Both the parent and sub-agent
  `session_start` payloads now stamp it, matching the Python sensor.

## v0.5.2 — 2026-05-31

Quality + observability release. Wraps up the full-repo audit
findings (every reviewer DIRTY item closed) and ships two
operator-visible follow-on fixes surfaced by reviewing the v0.5.1
audit branch against the live dashboard: a generic
``clientIncursMeteredCost`` predicate so subscription-style coding
agents (Claude Code today; Codex / Cursor / future additions
automatically) get cost UI suppressed without per-component
edits, and gating of Claude Code's ``<synthetic>`` model literal
so it can no longer leak into emitted pre_call / post_call /
session_start events. No schema migrations, no Helm-operator
breakage; safe to upgrade in place.

### Fixed

- **Claude Code's ``<synthetic>`` model literal no longer leaks
  into emitted events.** Claude Code stamps
  ``model: "<synthetic>"`` on assistant transcript records it
  synthesises for internal orchestration (Agent SDK observer
  sessions, tool-result coordination passes). The plugin's
  ``resolvePreCallModel`` was forwarding that literal verbatim,
  producing pre_call / post_call / session_start events whose
  MODEL column rendered as the literal string ``<synthetic>``
  in the dashboard's Events table. Adds ``SYNTHETIC_MODEL``
  constant and ``isRealModel(model)`` predicate to
  ``plugin/hooks/scripts/observe_cli.mjs`` and gates the five
  model-resolution sites (``readTurns`` group assignment with
  upgrade-on-real-record-after-synthetic logic,
  ``resolvePreCallModel`` candidate chain, ``basePayload.model``,
  SessionStart resolution, ``ensureSessionStarted`` fallback).
  Historical rows are left in place — the source is now fixed
  and future events will not accumulate.
- **Per-agent swimlane modal hides ``Cost (7d)`` for
  subscription clients.** The agents table already rendered an
  em-dash for Claude Code rows (no per-call cost attributable
  for an Anthropic subscription), but the per-agent swimlane
  modal still showed a meaningless ``Cost (7d)`` KPI tile.
  Introduces ``clientIncursMeteredCost(clientType)`` in
  ``dashboard/src/lib/agent-identity.ts`` — returns ``true``
  only for the Flightdeck sensor; every other client type
  (Claude Code, ``null``, ``undefined``, future additions)
  defaults to subscription-style and inherits the suppressed
  treatment with zero component edits. ``AgentTableRow.tsx``
  swaps its direct ``ClientType.ClaudeCode`` check for the
  predicate; the modal omits the tile entirely rather than
  rendering a placeholder em-dash. Opt-in extension via an
  ``||`` chain alongside an entry in ``api/internal/store/
  pricing.go`` when a future client *does* incur metered cost.

### Reliability + correctness (Go)

- ``workers/internal/writer/postgres.go::ReconcileStaleSessions``
  swaps string-concatenated INTERVAL fragments for
  ``make_interval(secs => $1)`` with ``time.Duration``-typed
  thresholds, eliminating an interpolation surface and tying
  the SQL to the typed Go constant.
- ``api/internal/ws/hub.go`` LISTEN / UNLISTEN now route the
  channel-name identifier through ``pgx.Identifier.Sanitize``
  before interpolation. ``NotifyChannel`` is a package-level
  constant so the surface was already closed in practice; the
  explicit sanitiser blocks a future refactor from accidentally
  opening it.
- ``slog.Warn`` on three previously-discarded error sites
  (analytics prev-period scan, ``BumpAgentSessionCount``,
  timestamp-parse fallback) so transient failures surface in
  structured logs instead of silently degrading.
- Token validation cache (api + ingestion) now keys on
  ``hex(sha256(token))`` rather than the raw token string, so
  a memory dump of the cache map cannot yield plaintext
  credentials.

### Observability + UX (TypeScript / React)

- ``fetchAnalytics`` accepts an ``AbortSignal`` and the
  ``useAnalytics`` hook threads it through, so in-flight
  analytics requests are cancelled when the caller re-renders
  with new params (no stale-data race).
- ``TimeRange`` imports unified onto ``@/lib/constants``;
  ``TIMELINE_RANGE_MS`` deduplicated.
- ``ALL_AGENTS_SENTINEL`` named constant replaces the
  ``"__all__"`` magic string at every site that round-trips
  the "All Agents" filter selection.
- Browser feature-detection moves from the deprecated
  ``navigator.platform`` to ``navigator.userAgent``.
- Shared ``scrollToAgentRow`` helper extracted so swimlane
  + table both target the same row geometry.
- Buttons get explicit ``type="button"`` and
  ``aria-expanded`` / ``aria-pressed`` attributes where they
  toggle visible state; ``DateRangePicker`` inputs get
  ``aria-label``.

### Python (sensor / playground / tests)

- ``ruff format`` + ``ruff check --fix`` swept across the
  sensor library, playground demos, and tests (unused
  imports, f-string normalisation, ``SIM105`` →
  ``contextlib.suppress``, etc.).
- ``os.path`` → ``pathlib.Path`` migration in
  ``sensor/flightdeck_sensor/core/context.py`` and
  ``playground/run_all.py``.
- Extracted named constants
  (``_RETRY_COUNTER_LRU_SIZE``,
  ``_DEFAULT_GRACE_PERIOD_MS``) with docblocks explaining
  the chosen values.
- Rationale comments added to fail-open ``except`` blocks
  (``mcp_policy.py``, ``context.py``).
- Per-file-ignores in ``pyproject.toml`` for intentional
  framework-name test doubles.

### Security + supply chain

- ``api/Dockerfile``, ``ingestion/Dockerfile``,
  ``workers/Dockerfile`` switch to a non-root ``USER``
  (``flightdeck`` system account on the Alpine base).
  ``.github/workflows/ci.yml`` asserts ``id -u != 0`` at
  test time as a regression gate.
- ``dashboard/nginx.conf`` adds browser security headers
  (``X-Frame-Options: DENY``, ``X-Content-Type-Options:
  nosniff``, ``Referrer-Policy: strict-origin-when-cross-
  origin``, baseline ``Content-Security-Policy``) on every
  ``location`` block — nginx's ``add_header`` inheritance
  rules require the duplication.
- Every third-party GitHub Action in ``.github/workflows/
  ci.yml`` (notably ``azure/setup-helm``) is pinned to an
  immutable commit SHA with a human-readable tag comment.

### Architecture + docs

- ``ARCHITECTURE.md`` events / event_content / sessions /
  agents DDL blocks and the endpoint inventory reconciled
  against ``docker/postgres/migrations/`` and the current
  router registrations; pre-existing phantom-column and
  index-name drift from D158 closed.
- ``RELEASING.md`` filled in (was a placeholder);
  ``CONTRIBUTING.md`` and ``METHODOLOGY.md`` phase
  references cleaned per the "no D-numbers in living docs"
  rule.
- Plugin ``README.md`` ``agent_type`` corrected from
  ``developer`` to ``coding`` to match the locked
  vocabulary (CLAUDE.md rule 40a.A).
- New ``SECURITY.md`` (vulnerability reporting via the
  GitHub Security advisory path) and ``CODE_OF_CONDUCT.md``
  (contributor-covenant style).
- Reviewer guidelines: ``no D-number references in living
  docs`` rule reconciled across CLAUDE.md and
  ``.claude/agents/guidelines/architecture.md``.

### Tests

- ``dashboard/tests/unit/agent-identity.test.ts`` (new) —
  four predicate cases for
  ``clientIncursMeteredCost``: sensor, ClaudeCode, null /
  undefined, and a future-client cast.
- ``dashboard/tests/unit/PerAgentSwimlaneModal.test.tsx``
  — split the KPI-tile coverage into 4-tile (ClaudeCode)
  and 5-tile (sensor) cases.
- ``dashboard/tests/e2e/T114-per-agent-modal-cost-tile-
  conditional.spec.ts`` (new) — locks the 4-vs-5 contract
  end-to-end against the seeded dev stack under both themes.
- ``plugin/tests/observe_cli.test.mjs`` — ``isRealModel``
  predicate block, ``readTurns`` synthetic-skip + null-when-
  only-synthetic tests, and a SessionStart integration test
  asserting a ``<synthetic>`` hook payload resolves to
  ``model: null`` in the emitted ``session_start`` event.
- ``crewai`` test imports guarded with ``importorskip`` so
  the suite is green when the optional dependency is
  absent; deadline-poll + poll-until-settle flake fixes;
  new ingestion event-type validator boundary test; four
  framework playground demos updated for the MCP-args →
  ``event_content.tool_input`` migration.

### Verified against branch HEAD

- ``golangci-lint run`` clean across ``api`` / ``ingestion``
  / ``workers``; ``go test ./...`` green.
- ``ruff check .`` + ``ruff format --check .`` + ``mypy
  --strict flightdeck_sensor/`` clean; 503 sensor unit
  tests pass.
- Vitest **1153** / 1153; plugin Node ``--test``
  **100** / 100; 213 integration; 384 Playwright e2e
  under both ``neon-dark`` and ``clean-light``.
- Fresh-venv playground: 28 PASS / 1 SKIP / 1 pre-existing
  FAIL (``policy_demo_warn``, flagged separately as a
  pre-existing roadmap item).
- All 7 ``/audit-repo`` reviewers CLEAN; ts-principal +
  qa-engineer CLEAN on the cost-gate + synthetic follow-on
  fixes.

## v0.5.1 (2026-05-27)

Patch release on top of v0.5.0 with one user-visible bugfix, one
breaking change for Helm operators on the bundled-Postgres path, and
five additional hardening / infrastructure items deferred from v0.5.0.

### Breaking changes

- **Bundled Postgres password silent default removed (Helm operators
  on the bundled-Postgres path).** ``helm/templates/_helpers.tpl``
  used to fall back to the literal ``flightdeck`` when
  ``postgres.password`` was unset, which left every bundled-Postgres
  install sharing one well-known superuser credential. The chart now
  fails fast at render time with an actionable error message when
  both ``postgres.password`` and ``postgres.externalUrl`` are empty.
  **Upgrade action**: set
  ``--set postgres.password=<strong-password>`` on your next
  ``helm install`` or ``helm upgrade``, or set
  ``--set postgres.externalUrl=<dsn>`` to point at a managed
  database. Existing installs already have a password materialised
  into the Secret from the prior render; rotation is not forced by
  this release.

### Fixed

- **Agents table family grouping sticks under any sort.** Children of a
  busy parent agent (e.g. a long-lived ``omria@Omri-PC`` Claude Code
  session that has spawned 5+ further sessions since starting a
  sub-agent) floated away from their parent under every ``/agents``
  sort because parent resolution walked only
  ``AgentSummary.recent_sessions``, which is capped at 5 per agent on
  both the server (``RecentSessionsPerAgent``) and the client
  (``RECENT_SESSIONS_WINDOW``). When the spawn-context session rolled
  out of the parent's own 5-row window the linkage couldn't resolve
  and the child sorted independently. The same windowing class
  mislabelled the topology pill as ``lone`` instead of ``↳ child of
  X``. Three-layer fix:
    1. **api**: ``RecentSession`` now projects ``parent_agent_id``
       directly via a SQL self-join on ``sessions.parent_session_id``.
       Authoritative — immune to every windowing scheme. The
       ``RecentSession`` JSON gains an optional ``parent_agent_id``
       field (``omitempty``, backwards-compatible).
    2. **dashboard sort / grouping** (``lib/agents-sort.ts``,
       ``components/agents/AgentTable.tsx``): ``resolveParents``
       prefers the direct projection; falls back to a combined
       ``recent_sessions`` + fleet flavors session map.
       ``sortAgentsWithFamilies`` and ``deriveFamilyDescendantSet``
       now accept an optional ``fleetFlavors`` argument.
    3. **dashboard relationship pill** (``lib/relationship.ts``,
       ``components/fleet/TopologyCell.tsx``,
       ``components/agents/AgentDrawer.tsx``): ``deriveRelationship``
       and ``deriveAgentLinkage`` accept an optional agents roster
       and apply the same direct-projection-first pattern so the
       ``↳ child of X`` pill resolves for windowed parents.
- **/agents pagination test (T61) is robust to extra agents.** The
  prior gate compared visible-row count against PAGE_SIZE (always 50
  when pagination is active), which flipped the assertion the wrong
  way as soon as the fleet exceeded one page. New gate reads the
  pagination footer's own presence.

### Security / hardening

- **GitHub Actions in ``release.yml`` are pinned to commit SHAs.**
  All seven actions (``actions/checkout``, ``actions/setup-python``,
  ``pypa/gh-action-pypi-publish``, ``docker/login-action``,
  ``docker/setup-buildx-action``, ``docker/build-push-action``,
  ``softprops/action-gh-release``) now reference an immutable SHA
  with the human-readable tag preserved as a comment. Closes the
  supply-chain gap where a compromised major-version tag could
  swap action code under a release run.
- **Plugin warns when the seed token ``tok_dev`` is in use.**
  ``observe_cli.mjs`` now emits a single ``[flightdeck] WARN:`` line
  on stderr per hook invocation when ``FLIGHTDECK_TOKEN`` is unset,
  surfacing the misconfiguration to operators who shipped the plugin
  without configuring a real token. Suppress with
  ``FLIGHTDECK_QUIET=1`` in suites that intentionally exercise the
  zero-config default-token path.

### CI

- **Helm chart lint + render gate.** New ``helm`` job runs
  ``helm lint`` and exercises the password-required contract: bare
  ``helm template`` must fail with the actionable message; with
  ``--set postgres.password=...`` it must succeed; with
  ``--set postgres.externalUrl=...`` it must skip the password
  requirement entirely. Pinned to ``helm v3.16.2``.
- **Marketplace manifest schema gate.** New ``marketplace-schema``
  job validates ``.claude-plugin/marketplace.json`` against the
  Claude Code plugin contract: required top-level keys, required
  per-plugin keys, ``source.ref`` must be a tag (``vX.Y.Z``) rather
  than a moving ref like ``main``, and ``plugin.version`` must match
  ``source.ref`` sans the ``v`` prefix. Catches the class of bug
  where a version bump forgets to update the marketplace ref.

### Docs

- **Swagger ``info.version`` reads ``0.5.1`` (was ``0.1.0``).**
  ``api/cmd/main.go`` ``@version`` annotation updated and
  ``api/docs/`` regenerated. Eliminates the QA-flagged drift between
  the deployed API version and its self-reported OpenAPI metadata.
- **Stale config.go auth comment refreshed.** ``Load()`` doc-comment
  no longer references the v0.3.0 auth posture verbatim; the
  scaffolding rationale stands but the current bearer-token / admin
  endpoint surface is described.
- **Helm version refs bumped** across ``Chart.yaml``, ``values.yaml``,
  ``values.prod.yaml``, ``templates/_helpers.tpl``,
  ``templates/postgres/statefulset.yaml``, ``README.md`` Helm
  section, ``.claude-plugin/marketplace.json`` (version + source.ref),
  ``plugin/.claude-plugin/plugin.json``, ``plugin/package.json``.

### Tests

- Dashboard unit: 1140 → 1154 tests (+14: 9 ``agents-sort`` covering
  the windowing regression + explicit row order per sort column +
  direct-projection-wins-over-walk, 5 ``relationship-linkage``
  covering ``deriveRelationship`` via agents roster for both child
  and parent branches).
- API integration: ``TestGetRecentSessionsByAgentIDs_ParentAgentIDProjected``
  (with ``t.Cleanup`` so the seeded rows don't pollute the shared
  dev DB across runs).
- New ``T113-agents-table-family-grouping-sticky.spec.ts`` E2E spec
  (4 specs × 2 themes = 8 runs) under STATUS DESC, AGENT name ASC,
  TOKENS_7D DESC, plus parent-rows-never-carry-data-topology-child.

## v0.5.0 (2026-05-26)

First release since v0.3.1. Consolidates every change merged to ``main``
between v0.3.1 (Apr 22) and now (May 26), including work originally
drafted as ``v0.4.0 Phase 1`` (agent identity model) and ``v0.5.0
Phase 4`` (agent communication coverage hardening). Highlights:

- **Plugin marketplace.** ``/plugin marketplace add
  flightdeckhq/flightdeck`` followed by ``/plugin install
  flightdeck@flightdeck-plugins`` is now the one-command install path
  for Claude Code agents.
- **Agent identity model (D115).** Every event carries a deterministic
  ``agent_id`` derived from ``(agent_type, user, hostname, client_type,
  agent_name)``; new ``agents`` table and Fleet view that groups
  sessions by agent rather than treating each session as a standalone
  blob.
- **Agent communication coverage hardening.** Sensor now emits
  ``embeddings``, ``llm_error`` (14-entry taxonomy), and comprehensive
  streaming semantics. Closes the "we observe what we claim to
  observe" gap before launch.
- **MCP Protection Policy.** Per-server allow/block rules with
  operator-actionable enrichment, evaluated in the sensor's MCP
  interceptor and surfaced on the Investigate page.
- **Dashboard polish.** Per-agent landing page, sparklines for cost
  and sessions, semantic stroke palette, sub-agent indentation (live
  via WebSocket, no refresh), global search overhaul, swimlane resize
  + collapse fixes, shared table primitive (D163) consolidating
  Agents / Events.
- **Helm chart.** Bumped to ``version: 0.5.0`` / ``appVersion: 0.5.0``
  with default ``image.tag: v0.5.0``.

The sections below preserve the per-feature narrative in the order
the work landed.

### Agents page KPI sparklines — semantic palette + Cost / Sessions coverage

- **Cost and Sessions cells now render sparklines** alongside their
  numeric totals, matching the existing pattern on Tokens / Latency
  p95 / Errors. The Cost sparkline is skipped on Claude Code agents
  (Flightdeck has no pricing for them, so the cell still falls
  through to a bare em-dash); the Sessions sparkline lights up on
  every row.
- **Semantic stroke palette** per axis: errors → ``var(--danger)``
  (red), cost → ``var(--warning)`` (amber), sessions →
  ``var(--chart-2)`` (cyan), tokens + latency p95 stay on the brand
  ``var(--accent)``. Previously every sparkline rendered the brand
  accent regardless of axis, which made the errors line read as
  generic activity rather than an alert. The palette lives in a
  pure ``strokeForAxis`` helper in ``AgentSparkline.tsx`` and is
  unit-tested against every axis so a future addition cannot drop
  the colour mapping silently.
- **Sparkline Y-axis auto-fits to the data range** via
  ``<YAxis hide domain={['dataMin', 'dataMax']} />``. Recharts'
  default ``[0, dataMax]`` domain squashed sub-cent cost values
  (0.001 – 0.005) against the zero anchor and the cost line read
  flat even when the underlying daily totals fluctuated. Anchoring
  on the data's actual min/max expands the visible range to fit
  whatever variation exists. Net effect on the other axes is a
  no-op when the series already contains a zero point; for the
  cost axis it's a load-bearing fix.
- **New E2E (T112)** locks the contract under both themes: a
  sensor agent's Cost cell carries a sparkline; every row's
  Sessions cell carries a sparkline; the rendered SVG ``<path>``
  strokes match the semantic palette; a Claude Code agent's
  Cost cell shows a bare em-dash with NO sparkline.
- **T89 helper updated** to query the cost cell as
  ``td[data-testid^="agent-row-cost-"]`` so the existing prefix
  selector keeps matching the cell after the inner total-span
  testid was added.

### Fixed

- **Sub-agent indent on /agents now lands the moment a child row
  appears via WebSocket.** Previously the indent only appeared
  after a full browser refresh: the fleet store's live-update path
  left the agent rollup's ``recent_sessions`` stale and did not
  insert brand-new agents into ``agents[]`` at all, so the
  descendant resolver couldn't see the parent / child edge until
  the next `/v1/fleet` refetch returned. The live path now
  head-prepends the new session into the matching agent's
  ``recent_sessions`` (capped at the same 5-row window the
  server-side rollup uses) and synthesises a minimal
  ``AgentSummary`` row for a brand-new agent_id; the in-flight
  refetch still runs and replaces the synthetic row with the
  authoritative shape moments later. Regression-locked by a new
  Vitest suite under ``fleet-applyUpdate-live-descendant.test.ts``.
- **Sub-agent rows render flush with parents in the Fleet swimlane**
  (regression from D157). The swimlane-row-label strip carried a
  flat inline ``paddingLeft: 12`` to reserve room for the
  absolutely-positioned AgentStatusBadge, which beat the
  ``[data-topology="child"] .swimlane-row-label { padding-left:
  28px }`` rule in globals.css via inline-style specificity and
  silently killed the child-row indent introduced by D126. The
  inline value now branches on the row's ``topology`` prop
  (``28`` when ``"child"``, ``12`` otherwise) so the child indent
  lands without giving up the badge-clearance contract (T49 still
  passes). T46 grew a computed-style assertion that locks the
  28 / 12 contrast under both themes so a future inline-flatten
  regression surfaces immediately.

### Global search overhaul

The Cmd/Ctrl+K command palette now searches events by type
(curated terms plus raw literals), routes hits to the right
drawer without yanking the operator off-page, and shows a
visible focused-row highlight (D162).

- **Events search expanded.** ``GET /v1/search?q=`` matches
  the events ``event_type`` column directly, and a curated
  English term map (``llm`` / ``tool`` / ``policy`` / ``error``
  / ``embedding`` / ``mcp`` / ``session`` / ``block`` /
  ``directive``) expands to the right ``event_type`` set so
  typing "LLM" surfaces ``pre_call``, ``post_call``, and
  ``llm_error`` even though no event_type literally contains
  "LLM". Raw literals (``post_call``, ``warn``, ``resource``,
  ``attached``) still work via the substring path. Curated map
  lives in ``api/internal/store/search.go::curatedEventTypeTerms``
  and is unit-tested as the source of truth.
- **Agents search broadened.** ``q=`` now ILIKEs ``hostname``
  and ``user_name`` in addition to ``agent_name``, so a query
  for the device or operator surfaces the agent even when
  agent_name doesn't embed them (test fixtures, cloud agents,
  multi-tenant seeded rows).
- **Cross-field ranking.** Results within each entity sort
  exact > prefix > substring, with explicit cross-field
  precedence inside each tier — events: event_type >
  tool_name > model; agents: agent_name > hostname > user_name;
  sessions: session_id > flavor > host > model. Recency
  (``occurred_at`` / ``last_seen_at`` / ``started_at`` DESC) is
  the per-tier tiebreaker. The curated map sits between exact
  and prefix (rank 3) so a semantic match for ``LLM`` outranks
  a coincidental substring hit on the same row.
- **Visible focused-row highlight + auto-scroll.** The
  pre-fix palette used ``bg-primary/10`` on a hex-valued CSS
  variable, which Tailwind v3 cannot channel-split — the
  resulting class compiled to no background and the keyboard-
  navigation marker was invisible. Replaced with solid
  ``bg-surface-hover`` + ``border-l-2 border-primary``;
  focused row now also calls ``scrollIntoView`` so arrowing
  past the listbox's max-h-80 viewport keeps the row in view.
- **Recent agents jump list.** The empty-state hint ("Type at
  least 2 characters") is replaced with the 5 most-recently-
  seen agents fetched via the existing
  ``/v1/agents?sort=last_seen_at&order=desc&limit=5``.
- **Matched substring bolding.** Each search hit's display
  text bolds the case-insensitive match of the query via a
  client-side ``<Highlight>`` helper. Pasted queries with
  ``_`` or ``%`` are matched literally (regex-escaped).
- **Routing pivot (D162).** Agent hits open
  the AgentDrawer overlay via ``?agent_drawer=<id>`` on the
  current route instead of navigating to ``/events?agent_id=``.
  Event hits open the EventDetailDrawer overlay via
  ``?event=<eid>&event_session=<sid>`` — a distinct param
  pair so the run drawer (``?run=``) cannot mount
  simultaneously. Run hits still navigate to
  ``/events?run=<id>``.
- **Canonical EventRow.** The palette's event rows render the
  same ``EventTypePill`` ``/events`` + the run drawer + the
  agent drawer use, so a ``post_call`` (or any event type)
  reads byte-identically across all four surfaces.
- **Row parity across agent / run / event groups.** Agent
  rows surface the same identity cluster the ``/agents`` table
  row uses — ``ClaudeCodeLogo`` for Claude Code clients, the
  ``ClientTypePill`` (CLAUDE CODE / SENSOR — the brand label
  operators recognise, not the autonomy axis), and a state
  chip — instead of bare name + grey ``agent_type`` text. Run
  rows surface ``ProviderLogo`` + ``model`` (already on the
  wire, previously unused). Recent agents in the empty state
  pick up the same primitives. The ``/v1/search`` agents
  response gains ``client_type`` and ``state`` (derived via
  the shared ``agentStateRollupSQL`` LATERAL so ``/v1/search``
  and ``/v1/agents`` agree on each agent's rolled-up state).
- **L33 sweep.** Fixed five other places in the dashboard
  where Tailwind alpha modifiers on hex CSS vars compiled to
  no background — badge variants, scope chips on
  ``/policies``, primary + destructive button hover, and the
  Directives / Policies / Settings error banners.

### Brand assets

The v2.2 Flightdeck brand lands across the dashboard chrome
and the README — themed lockup in the nav, a real favicon set
in the browser tab, and a centered hero block on GitHub.

- **Per-theme nav lockup.** The plain "Flightdeck" text in the
  top nav becomes a themed SVG lockup linked to Fleet. The
  navbar height grew slightly so the lockup sits balanced with
  the link bar; clicking the lockup is the canonical home-link
  affordance, in line with the link bar's "Fleet" item.
- **Favicon set.** ``dashboard/index.html`` now ships
  ``<link rel="icon">`` entries for 16/32/48/192 px PNGs plus
  the 180 px apple-touch-icon — pulled from the v2.2 source
  app-icon and cropped edge-to-edge so the rounded tile fills
  the tab cleanly at every size.
- **README hero.** The plain ``# Flightdeck`` h1 becomes a
  centered, theme-aware ``<picture>`` block driven by the same
  two lockup SVGs the navbar uses. GitHub's ``<themed-picture>``
  wrapper handles the dark / light swap against the user's
  GitHub UI theme. One asset source backs both surfaces; no
  drift between repo page and dashboard.

### Consistent table styling

Every tabular surface in the dashboard renders through one
shared primitive, so the cross-page drift between Agents (11px
headers, 8/12 padding) and Events (10px headers, 7/12 padding)
is gone and any future table inherits the same contract by
importing two components.

- **Shared table primitive.** New
  ``dashboard/src/components/ui/table.tsx`` exports ``Table``,
  ``TableHeader``, ``TableBody``, ``TableRow``, ``TableHead``,
  and ``TableCell`` — thin shadcn-style wrappers over native
  table elements with Tailwind classes (no inline ``style``
  props on table internals). One canonical 11/12/px3/py2 spec
  for header / body cells, ``border-b border-border`` +
  ``bg-surface`` on header rows,
  ``border-b border-border-subtle`` on body rows, and an
  ``interactive`` prop on ``TableRow`` for the hover + cursor
  pattern on clickable rows.
- **Agents and Events migrated.** ``AgentTable.tsx`` +
  ``AgentTableRow.tsx`` (``/agents``) and the inline events
  ``<table>`` + ``EventRow`` in ``Investigate.tsx``
  (``/events``) now render through the primitive. Same header
  size, same row density, same padding, same dividers, same
  row hover. Headers left-align over their values; the prior
  drift between the two pages is gone. Behaviour preserved
  verbatim: sort state + family grouping + sparklines on
  ``/agents``; event-type pill + client/agent badges +
  framework pill + capture indicator on ``/events``.
- **mono-for-data / UI-font-for-labels.** ``TableCell`` has a
  ``mono`` prop that switches the cell to ``font-mono``. The
  canonical content rule: numbers, measurements, IDs,
  timestamps, and model strings use ``mono``; names, flavors,
  labels, and prose use the default UI font.
- **Theme-aware topology pill.** ``TopologyCell`` (the
  TOPOLOGY column on ``/agents``) renders as a rounded tinted
  pill across all three modes — accent tint for ``child`` /
  ``parent`` (clickable), muted tint for ``lone`` (static).
  The pill foreground is driven by a per-theme CSS variable
  (``--topology-pill-fg``) so the colour recolours instantly
  on the Nav theme toggle without remounting.

### Per-agent landing page + UI reshape

The per-agent landing page (`/agents` page + agent drawer), the
Fleet swimlane reshape, and the event-grain Events page (D157).

### Added

- **`/agents` page sidebar gains 9 runtime-context facets.**
  HOST, USER, OS, ARCH, GIT BRANCH, GIT REPO, ORCHESTRATION,
  PYTHON, PROCESS join the four existing groups (STATE, AGENT
  TYPE, CLIENT, FRAMEWORK). Icons match `/events` exactly so
  the two sidebars read as one family. Chip flip is
  instantaneous — filtering stays client-side over the loaded
  roster, no extra API roundtrips. Group hides when no agent
  carries a value in the dimension. Composes AND across
  dimensions and OR within.
- **Orchestration facet chips render the platform's brand
  glyph** on `/agents`, `/events`, and the Fleet CONTEXT
  section — Docker whale, Kubernetes wheel, AWS ECS hexagon,
  Google Cloud Run cloud, plus the generic Container fallback
  for unrecognised values. Matches the orchestration icon the
  session drawer surfaces in its metadata bar.
- **`/agents` table sparkline gains a hover tooltip** showing
  the formatted value in the column's native unit (tokens,
  latency, integer error count, or USD cost) plus the bucket's
  calendar date. The sparkline tile is **read-only** —
  clicking it never opens the agent drawer; only clicks on
  the rest of the row do.
- **`/events` page facet sidebar surfaces the 9 runtime-context
  dimensions.** OS, ARCH, HOST, USER, GIT BRANCH, GIT REPO,
  ORCHESTRATION, PYTHON, PROCESS join the sidebar with category
  glyphs (OSIcon for the OS column, OrchestrationIcon for the
  orchestration column, lucide glyphs for the rest). Each chip
  click writes a repeatable URL param (`os`, `arch`, `host`,
  `user`, `git_branch`, `git_repo`, `orchestration`,
  `python_version`, `process_name`) and re-fetches the event
  list with the filter applied server-side. EVENT TYPE and
  POLICY facet rows now render the colored `EventTypePill`
  inline (matching the table-row badge chroma) instead of plain
  text; the remaining icon-less facets (MATCHED ENTRY,
  ORIGINATING CALL, TERMINAL) gain neutral category glyphs so
  the sidebar reads as one icon family.
- **`/v1/events` runtime-context facets + filters (D160).** Nine
  new dimensions sourced from `sessions.context` join the
  event-grain facet sidebar + filter set: `os`, `arch`, `host`,
  `user`, `git_branch`, `git_repo`, `orchestration`,
  `python_version`, `process_name`. Each resolves through the
  existing sessions JOIN; new partial expression indexes on
  `sessions((context->>'<key>'))` (migration 000024) back both
  the facet GROUP BY scans and the filter predicates. Loaded
  benchmark on the dev stack: `?facets=true` p50 = 44 ms,
  p95 = 48 ms (10 sequential calls, ~7000 events). `pid`,
  `git_commit`, and the orchestration sub-keys
  (`k8s_pod` / `compose_project` / ...) stay display-only on
  the agent drawer's context panel — they're high-cardinality
  or not useful for grouping.
- **`/agents` route — one-row-per-agent table.** SentinelOne-grade
  list with KPI sparklines (Tokens / Latency p95 / Errors / Sessions
  / Cost, all 7-day totals + day-bucketed sparklines over the
  trailing 7 days, sourced from `GET /v1/agents/:id/summary`). Filter
  chips compose AND across dimensions and OR within: `state`,
  `agent_type`, `client_type`, `framework`. Sortable column headers (the
  numeric column totals are the sort key; the sparkline tiles are
  visual). Pagination defaults to page size 50. A row click opens
  the agent drawer; the STATUS column chip (column 2) opens the
  per-agent swimlane modal; the actions cell on the right edge
  carries an **Events ↗** quick action. Per-agent KPI values are
  cached on first load and updated in place from live activity,
  so the table never fully re-renders when an event arrives.
- **Per-agent swimlane modal.** Clicking the STATUS chip on any
  `/agents` row opens a large modal dialog containing
  a single-agent swimlane scoped to that agent's flavor only.
  Header carries agent name + topology pill + status badge + KPI
  totals summary + an explicit close `×`. Time-range picker
  (1m / 5m / 15m / 30m / 1h, defaults to 1m, sourced from the
  shared `TIME_RANGE_OPTIONS` / `DEFAULT_TIME_RANGE` constants)
  affects the modal's events only — the `/agents` table
  sparklines remain fixed at 7d/day. **Show sub-agents** toggle
  defaults ON for parents and is disabled + off for lone agents;
  when ON, the modal renders the parent row plus every sub-agent
  row with the connector overlay linking each parent to its
  sub-agents. A scoped `LiveFeed` strip mounts below the swimlane
  body, filtered to the same flavor set the lanes use, so the
  feed and the lanes always agree. Clicking an event circle or
  feed row inside the modal opens the event detail panel stacked
  above the modal without closing it. Closing the modal
  preserves the `/agents` table's scroll position.
- **Agents nav link.** Added between Fleet and Events in the top
  nav.
- **`AgentSummary.recent_sessions` on `GET /v1/fleet`.** Each
  agent row carries a per-agent rollup of its most-recent sessions
  (capped at 5 per agent, newest-first by `started_at`, with
  `session_id` ascending as a deterministic tie-breaker). Fetched
  in a single batched query per fleet page; lean projection
  (identity + lifecycle + `framework` attribution + sub-agent
  linkage; no enrichment columns). The `framework` field
  (bare-name `sessions.framework`) backs the `/agents` page
  framework filter chips. The Fleet swimlane prefers this embedded
  rollup over the paginated `/v1/sessions` intersection, so an
  agent's row renders event circles regardless of where its
  sessions fall in the global sessions page window.
- **Events table identity enrichment.** Each row on the `/events`
  page now reads at a glance for "who fired this" and "how it ran":
  the AGENT cell shows the firing agent's `client_type` pill and
  `agent_type` badge beside the agent name, and the MODEL cell
  shows the provider logo and a `framework` pill beside the model
  (for LLM events). Events that carry captured prompt content show
  a prompt-capture indicator in the DETAIL cell. `GET /v1/events`
  projects `framework` / `client_type` / `agent_type` onto every
  returned event via a join to its session; no columns were added
  to the table.
- **`/v1/analytics?filter_agent_id=<uuid>`.** Scopes any analytics
  metric (including the four sub-agent-aware metrics) to events
  from sessions owned by a single agent. UUID validated at the
  handler boundary; composes with the other `filter_*` params via
  AND.
- **`GET /v1/agents/{id}/summary`.** Per-agent activity summary
  over a 1h / 24h / 7d / 30d window. Returns totals (tokens,
  errors, sessions, cost_usd, latency_p50_ms, latency_p95_ms)
  and a per-bucket series. Errors count `event_type='llm_error'`
  only; latency percentiles use `event_type='post_call'`,
  matching the analytics endpoint convention. Default bucket
  derived from period (1h/24h → hour, 7d/30d → day).
- **Run boundary glyphs on the swimlane.** Each agent row
  carries per-run glyphs at the start X and end X: a filled
  play-button triangle (▶) at the start and a filled solid
  square (■) at the end. The square is sized at ~1.3× the
  triangle's bbox area so the closure reads heavier than
  the opening — operators scan rows for the square to find
  where a run actually closed. Hover on either glyph
  surfaces a tooltip with `run_id` + start + end (or
  `running`) + state + total tokens. Click on either glyph
  opens the session drawer scoped to that run. Concurrent
  runs of the same agent render glyph pairs on offset
  anchors (top edge / bottom edge); active / idle / stale
  / lost runs render only the start triangle — absence of
  the end square communicates "still running."
- **Agent status badge on swimlane rows.** At the right edge of
  each swimlane row's label strip, a badge renders the agent's
  rolled-up state (the highest-priority state across the agent's
  runs). Active state shows a rotating gradient ring around the
  dot — see the `Changed` entry below for the shipped
  animation. Theme-agnostic.
- **`GET /v1/sessions?include_parents=true`.** Opt-in flag that
  augments the response with the parent session of every child
  session in the page, even when the parent falls outside the
  time-range filter or the `LIMIT` window. The Fleet swimlane
  opts in so a sub-agent whose parent fell off the 100-row page
  still resolves topology in the front-end relationship walk;
  the Events page omits the flag so its pagination math stays
  exact.
  `total` continues to count only filtered rows; `sessions[]`
  may exceed `total` when parents ride along.
- **Agent drawer.** A right-rail slide-in panel for drilling
  into one agent. Opens from a click on any `/agents` table row
  and from the agent-name in the Fleet swimlane label strip.
  Carries an identity header (name, client/agent-type, provider
  / OS / orchestration icons, status badge, topology pill,
  clickable sub-agent linkage pills), collapsible panels for the
  agent's MCP servers / latest runtime context / recent policy
  events, and two tabs: a paginated newest-first **Events** list
  and a paginated sortable **Runs** list. A Runs row opens the
  run drawer stacked over the agent drawer with a "Back to
  {agent}" breadcrumb. The drawer is deep-linkable — its open
  state rides the `?agent_drawer=` URL parameter, and the
  browser back button closes it.
- **`GET /v1/events` agent filter.** The bulk events query
  accepts an `agent_id` parameter, returning every event across
  all of that agent's runs. The `/v1/sessions` listing also
  gains an `attachment_count` field (the number of times a run
  was re-attached), surfaced as the agent drawer Runs-tab
  attached pill.
- **`/events` is now an event table.** The Events page lists
  individual events, one per row — timestamp, agent, run badge,
  event type, model / framework, a humanized detail string, and
  a status chip — newest-first, 50 per page. A row opens the
  event detail; the run-badge column opens the run drawer. The
  facet sidebar filters at event grain: agent, event type, error
  type, policy event, framework, model, close reason, estimated
  via, matched entry, originating call, MCP server, and a
  terminal toggle — each chip showing a live count.
- **`GET /v1/events` facet filters + counts.** The bulk events
  query gains filters for model, framework, and the event
  payload fields (error type, close reason, estimated via,
  matched entry, originating call context, MCP server,
  terminal), plus a `facets` mode that returns per-dimension
  chip counts over the active filter set.
- **`?run=` Events-page URL parameter.** The Events page
  drawer deep-link parameter is now `?run=<id>`; an old
  `?session=` link is accepted and redirected to `?run=` so
  existing bookmarks keep working.
- **"View entire run →" in the event detail drawer.** The event
  detail drawer's metadata section links to the full run drawer
  for the event's run.
- **`/events` facet sidebar icons.** Each facet chip now carries a
  per-dimension icon — provider logo on MODEL, framework pill on
  FRAMEWORK, client-type pill + agent-type badge on AGENT, a chroma
  dot on POLICY, and a category glyph on ERROR TYPE / MCP SERVER /
  CLOSE REASON / ESTIMATED VIA.
- **Top-of-page search bars on `/events` and `/agents`.** A
  full-width search input filters events server-side (a new `q`
  param on `GET /v1/events` — ILIKE across event type, model,
  session id, and the session's agent name and framework) and the
  agents roster client-side (name, agent_type, client_type,
  framework, recent-session model). Escape clears the filter.

### Changed

- **/agents table groups sub-agents directly under their
  parent.** Rows now form families: the active column sort
  orders families by the parent's (or lone agent's) sort key,
  and within each family the descendants render directly under
  their root, sorted among themselves by the same key. Holds
  for every sortable column. Depth-2 chains flatten to one
  indent level under the root family. Orphan children (parent
  not in the current view) render as single-row families at
  their own sort position so a filtered view doesn't silently
  hide a child. Pagination respects family boundaries — a
  family never splits across a page.
- **Agent drawer runtime-context panel shows the full session
  context.** The panel previously curated six keys (OS,
  Orchestration, Frameworks, Git branch, Git repo, Host) and
  dropped everything else. It now renders **every** populated
  key in `sessions.context`: the curated set (User, Host, OS,
  Arch, PID, Process, Python, Git branch, Git repo, Git commit,
  Orchestration, Frameworks) in fixed order with deliberate
  labels, followed by any other present key rendered
  generically (snake_case → "Title case", alphabetised) so a
  future sensor field is never silently hidden. `orchestration`
  rendered as an object expands into nested indented sub-rows
  (k8s pod / namespace / compose project / etc.). `mcp_servers`
  stays excluded — its dedicated MCP SERVERS panel above
  renders that data.
- **Agent drawer header redesigned for clearer affordances.**
  Four sibling rows in deterministic order: identity (with the
  close × anchored right), a plain-muted status + topology
  descriptor row (agent names now appear only in the linkage
  pills, not repeated in the status row), bordered icon+label
  action buttons (`Open in swimlane` / `Open in events`) that
  read as primary actions instead of bare accent-coloured text,
  and labelled **PARENT** / **SUB-AGENTS** sections that
  surface the navigation purpose of the linkage cluster.
  Depth-2 middle agents (with both a parent and children)
  render the descriptor `sub-agent • spawns N` and both
  linkage sections. Pills reuse the existing
  `.agent-status-chip` hover + focus-visible affordance so they
  read as clearly interactive.
- **Swimlane reshape: one row per agent.** Events from every one
  of an agent's runs stream onto a single timeline row. Sub-agent
  rows continue to render indented beneath their parent via
  `data-topology="child"` and `SubAgentConnector.tsx` Bezier
  paths from each parent spawn event to its child's first event.
- **Agent label strip ordering.** Left-to-right inside each
  swimlane row's left panel: optional `ClaudeCodeLogo` (when
  `client_type === "claude-code"`) → agent name →
  `ClientTypePill` → agent_type badge → provider icon → OS
  icon → orchestration icon → `RelationshipPill` (lone /
  ↳ parent / ⤴ N) → optional `SubAgentLostDot` →
  `AgentStatusBadge`. The provider / OS / orchestration icons
  derive from the agent's most-recent session; per-event
  provider logos on the event circles carry the granular
  per-call attribution.
- **Vocabulary rename (Session → Run) in dashboard chrome + docs.**
  Operator-facing strings ("Total Sessions" → "Total Runs",
  "Session States" → "Run States", "No sessions found" → "No
  runs found", etc.) updated across the dashboard, README, and
  sensor docstring prose. Wire-level identifiers (DB columns,
  event_type literals, the `session_id` kwarg, URL query params,
  type discriminants) are unchanged.
- **Route rename `/investigate` → `/events`.** The Vite router
  mounts the Investigate page component at `/events`; the
  nginx edge (dev + prod) serves a permanent 301 from
  `/investigate` preserving the query string. Internal links
  and the `/v1/agents` row navigation updated.
- **`/agents` filters moved to a left facet sidebar.** The
  top-of-table filter chip tier is now a left sidebar matching the
  `/events` page, each entry rendered with its identity icon. The
  Cost (7d) column renders an em-dash for Claude Code agents — cost
  applies only to sensor-instrumented agents — and its header
  carries an explanatory info-icon tooltip.
- **Unified event-type pill.** The run drawer, the `/events`
  table, and the agent drawer's Events tab now render the same
  `EventTypePill`, so the event-type indicator is identical across
  all three surfaces.
- **Swimlane left-panel sizing + agent-name truncation.**
  `LEFT_PANEL_DEFAULT_WIDTH` 320→460 so a typical
  `user@host/role` agent name plus the full pill chrome fits on
  first load without forcing a manual drag.
  `LEFT_PANEL_MAX_WIDTH` 500→640 so operators with long
  sub-agent role strings can drag wider. The agent-name link
  (`swimlane-agent-name-link`) ellipsis-truncates with
  `white-space: nowrap` + `overflow: hidden` +
  `text-overflow: ellipsis` directly on the link instead of
  inheriting `white-space: normal` from its flex ancestor, and
  carries an always-on `title` attribute equal to the full
  agent name so a hover reveals the complete value at any
  column width. The link additionally enforces a
  `min-width: 3rem` floor — at the 200-px panel minimum the
  trailing pills, provider/OS/orchestration icons,
  relationship pill, and status badge clip against the
  parent's `overflow: hidden` boundary before the name shrinks
  below readability (the previous `min-w-0` let the name
  collapse to 0 px at the floor while the operator-priority
  identifier vanished). The resize handle's transparent
  hit-area widened 6→10 px around the column's right border
  for a reliable grab target.
- **Fleet-wide ALL row is collapsible, default collapsed.**
  The aggregate pulse line above the AGENTS section now
  reduces to a 24-px chevron toggle bar by default; clicking
  the chevron expands the row to its full 36-px pulse pane.
  The preference persists to
  `localStorage[ALL_ROW_COLLAPSED_KEY]` so the choice
  survives reloads. The `/agents` page is now the dedicated
  fleet-overview surface; the ALL row's pulse remains one
  click away for the operators who want it.
- **/agents STATUS column relocated to second position + flashier
  active indicator.** The status column moved from the far-right
  actions cell to the second column (right after AGENT), rendered
  as a clickable chip with hover affordance that opens the
  per-agent swimlane modal. The actions cell now carries only the
  Events shortcut (the duplicate status badge is retired). The
  active-state animation is a rotating green gradient arc around
  the dot (replacing the previous fade pulse) and ships through
  the shared `StatusDot` primitive in
  `dashboard/src/lib/agent-status.tsx`, so the same indicator
  renders consistently across the Fleet swimlane, the /agents
  column chip, the per-agent swimlane modal header, and the
  agent drawer header. The ring rotates via `transform` on a
  pseudo-element (GPU-cheap) and degrades to a static soft glow
  under `prefers-reduced-motion: reduce`.
- **Per-agent swimlane modal — close X + scoped live feed.** The
  modal header gained an explicit close `×` (outside-click / Esc
  still work via Radix). A `LiveFeed` strip mounts below the
  swimlane body, scoped to the modal's session set: parent only
  when **Show sub-agents** is off, parent + sub-agents when on.
  Feed pipeline reads from / writes to the same `eventsCache`
  the swimlane uses (per-session `fetchSession` for the seed,
  `useFleetStore.lastEvent` injection for live ticks). Scope
  filter keys on `session_id` (not `flavor`) because
  `FlavorSummary.flavor` carries the agent_id UUID per D115
  while `AgentEvent.flavor` carries the seed-time flavor
  string — the two never match. The scope set is memoised
  behind a sorted-joined `scopedSessionIdsKey` string so the
  seed effect is stable across store mutations. The `/agents`
  page calls `useFleet()` for its side-effect so `lastEvent`
  is populated when the modal is opened from that route
  (`Fleet.tsx` already owned the subscription on `/fleet`).
  Feed row clicks open the event detail drawer already mounted
  inside the modal.
- **/agents KPI sparklines render the neutral dash placeholder
  for sparse data.** A series with fewer than two non-zero data
  points (e.g. an ancient agent whose only activity sits in a
  single 7-day bucket) used to render as a stray accent-coloured
  dot; the column now collapses any such row to the same
  placeholder dash the empty-series case already uses, so the
  KPI column reads consistently regardless of seed-data
  density.
- **Agent drawer header — deterministic four-row layout.** The
  header now lays out as four explicit sibling rows
  (identity + close `×`, status + topology, action links in
  their own row, sub-agent linkage pills only when present)
  with no `flex-wrap`. Pre-fix the action links shared a row
  with status + topology and right-aligned via `marginLeft:
  auto + flex-wrap`, so a wide topology label or sub-agent
  badge would push them onto a wrapping line — their position
  drifted between agents. The new layout pins the action-link
  row vertically regardless of topology width or sub-agent
  presence.

### Removed

- **`?view=table` Fleet view toggle + `AgentTable.tsx`.** Fleet
  renders the swimlane unconditionally. `TopologyCell` was
  extracted to `dashboard/src/components/fleet/TopologyCell.tsx`
  before the container deletion so future agent-listing surfaces
  can consume it.
- **Swimlane expand-row affordance.** The chevron-toggled
  expanded session-list drawer, its "Show older runs" pagination
  affordance, and the "View in Events →" deep-link are gone. The
  related fleet-store actions (`loadExpandedSessions`,
  `loadMoreExpandedSessions`) are removed. The full per-agent
  history surface is provided by the agent drawer.
- **`/agents?focus=` scroll-and-highlight.** The interim
  cross-page jump (a `?focus=<agent_id>` URL param that scrolled
  and highlighted a row on the `/agents` table) is retired. The
  Fleet swimlane agent-name click now opens the agent drawer
  directly.

### Fixed

- **Fleet swimlane — three visual / data regressions cleared.**
  (1) Sub-agent status badge (Active / Closed) appeared as a
  brighter tinted rectangle on child rows; badge now renders
  flush with its row tint.
  (2) Run-bracket hover tooltip on the lower of two stacked
  brackets was clipped at the row edge by the timeline panel;
  tooltip now floats above the clip boundary and stays fully
  readable.
  (3) Session drawer RUNTIME panel rendered MCP server entries
  as `[object Object]`; that field now defers to the dedicated
  MCP SERVERS panel below RUNTIME, which already renders the
  full per-server fingerprint.
- **Child-row status badge no longer reads as a grey rectangle.**
  The previous right-edge-anchor fix gave the badge wrapper
  ``background: inherit``, which resolved to a subtly different
  shade than the row container's
  ``var(--swimlane-row-child-bg)`` on child rows — the badge
  appeared inside a visible grey block instead of sitting flush
  on the row tint. The wrapper now paints the row tint
  variable directly (``var(--surface)`` on root rows,
  ``var(--swimlane-row-child-bg)`` on child rows), and extends
  the full row height so overflowing pills above and below the
  badge text are occluded cleanly without painting a
  visibly-different rectangle.
- **Swimlane right-edge clearance — badge, circles, and bracket
  tooltips.** Three related visual overlaps cleared in one
  bundle: (a) the `AgentStatusBadge` is now anchored
  `position: absolute; right: 0` inside the label strip with a
  solid `background: inherit`, so a wide topology pill no
  longer pushes the badge past the strip's right edge into the
  timeline panel area — visible on every row including child
  rows whose 28-px indent narrows the available content width;
  (b) event circles render 8 px inset from the timeline panel's
  left edge (`TIMELINE_LEFT_BUFFER_PX`) so the leftmost circles
  never crowd the badge boundary; (c) run-bracket tooltips on
  bottom-anchored brackets (concurrent runs staggered to the
  row's bottom half) anchor `bottom: 0` and extend UPWARD into
  the row rather than DOWNWARD past it, where the timeline
  panel's `overflow: hidden` clipped them.
- **Swimlane resize handle could not extend the agent-label
  column past 500 px.** The drag wiring was correct
  (`pointerdown` on the handle, `pointermove` + `pointerup` on
  `document`, clamped write-through to `localStorage`) but the
  upper clamp pinned the width at `LEFT_PANEL_MAX_WIDTH=500`.
  An operator starting from a stored 500-px width saw the
  rightward drag silently no-op: the `Math.min(500, …)`
  rejected every wider target and the rendered handle didn't
  move. Raising the cap to 640 px lets the drag continue
  through the previous wall; the visible 1-px column border
  and the localStorage round-trip are unchanged.
- **Sub-agent rows now materialise + render event circles +
  anchor connector overlays at default viewport.** The keep-alive
  watchdog forward-dated session-level timestamps but never bumped
  the AGENT row's `last_seen_at` (the worker stamps it on
  session_start only; subsequent tool_call events skip it). Result
  pre-fix: the agent's row sank into a "stale" bucket, the
  IntersectionObserver virtualized it off-screen at default
  viewport, the swimlane row never mounted, event circles never
  rendered, and the connector overlay reported
  `data-connector-count="0"` with zero paths even though the
  fixture's session was present in the API. The watchdog now
  bumps `agents.last_seen_at` whenever it forward-dates an
  active-role session.
- **Sub-agent rows on busy fleets no longer render as `lone`.**
  Deployments with more than ~20 active agents could push a
  sub-agent's parent off the 100-row swimlane fetch window;
  `deriveRelationship` then failed and the sub-agent stamped
  as topology="lone" instead of indented under its parent.
  The new `include_parents=true` flag on `GET /v1/sessions`
  pulls those parents back into the response so the front-end
  resolver finds them.
- **`SubAgentLostDot` stickiness.** A sub-agent that ran lost
  once and then recovered via state-revival kept the red `i`
  dot lit because the SwimLane scan looked for any historical
  lost session. The dot now fires only when the MOST RECENT
  session for a given sub-agent role is in `lost` state; an
  old lost run followed by a healthy retry leaves the dot off.
- **Sub-agent connector geometry anchors on first in-domain
  event.** `Timeline.tsx`'s connector pass previously picked
  `childEvents[0]` (the child's absolute first event) as the
  spawn anchor, then checked whether that timestamp fell inside
  the visible domain. Long-running child sessions whose
  `session_start` is at an old timestamp but which have fresh
  `tool_call` events from the keep-alive watchdog at NOW-30s
  failed that domain check and the connector skipped the pair —
  even though the child had visible event circles inside the
  window. The pass now picks the child's first event INSIDE the
  domain as the anchor, matching the swimlane's visible state.
- **Idempotent seed treats sessions missing `session_start` as
  incomplete.** `tests/e2e-fixtures/seed.py::_session_is_complete`
  previously gated only on event count + `phase4_extras`
  coverage. A session whose keep-alive extras
  (`mcp_tool_list` / `mcp_tool_call` / ...) survived a dev DB
  wipe but whose original `session_start` was gone would pass
  the completeness check and never re-emit `session_start`. The
  worker's lazy-create path stamped `context = NULL`, breaking
  the dashboard's MCP SERVERS panel for the `mcp-active`
  fixture. The check now also requires a `session_start` event
  in the events list; a session without one re-emits its full
  base sequence including the authoritative `context.mcp_servers`
  fingerprint.
- **Swimlane cluster sort follows sub-agent activity.** A sub-agent
  emitting an event now floats its whole parent + sub-agent cluster
  to the top of the swimlane: the fleet store resolves the parent
  from the child event's `parent_session_id` and bumps the parent
  row's activity timestamp, so a cluster kept alive entirely by its
  sub-agents no longer sinks into the stale / idle bucket.
- **Per-agent modal `LiveFeed` now honours the picker time window.**
  The modal's feed kept rendering every cached event regardless of
  the 1 m / 5 m / 15 m / 30 m / 1 h selection; only the swimlane
  lanes pruned to the picker. The feed now applies the same
  `occurred_at >= NOW − TIMELINE_RANGE_MS[r]` cutoff on every render,
  so narrowing 1 h → 1 m drops older rows and widening 1 m → 1 h
  re-exposes them without a re-fetch (the in-memory event cache is
  the strict superset).
- **Per-agent modal status badge sits next to the agent name.**
  `AgentStatusBadge`'s baked-in `ml-auto` is correct for the
  swimlane row strip (badge parks at the panel's right edge) but
  parked the badge visually in the middle of the modal header
  between the topology pill and the close `×`. The badge now
  accepts an `align` prop; the modal passes `align="inline"` so
  the badge hugs the name + topology pill on the left and the
  close `×`'s own `marginLeft: auto` anchors the right edge.
- **Per-agent modal swimlane shows the "now" pole at the right
  edge.** The Timeline's natural inner width
  (`leftPanelWidth + TIMELINE_WIDTH_PX` ≈ 1280 px) is wider than
  the 80 vw modal at typical viewport widths, so the scroll
  wrapper opens at `scrollLeft = 0` — the user lands at the
  OLDEST edge of the window and the now pole (the rightmost
  pixel of the timeline) gets clipped past the visible viewport.
  The modal now snaps `scrollLeft` to the rightmost position
  when it opens, when the picker range changes, and when the
  scope flips, so the existing now pole surfaces at the right
  edge of the visible swim viewport — matching Fleet's UX where
  the timeline naturally fits the page width.

### MCP Protection Policy + operator-actionable enrichment

Per-flavor enforcement of which MCP servers an agent is allowed to
talk to (D127–D132, D134–D147), plus operator-actionable enrichment
for every event family (D148–D154) and lifecycle correctness fixes
(plugin SessionEnd cache invalidation; worker `orphan_timeout`
reaper completing the close_reason vocabulary). Rides on the
existing `ClientSession` patch surface (D117) and the standard
event pipeline. Block decisions raise ``MCPPolicyBlocked``; warn
decisions log and pass through. See **D127–D132, D134–D154**.

### Added

- **Identity model.** Server identity is `(URL, name)`. URL is the
  security key; name is display + tamper-evidence. HTTP and stdio
  canonical forms locked. Fingerprint = sha256(canonical_url +
  0x00 + name); first 16 hex chars displayed (D127).
- **Two-scope policy model.** One global policy + zero or more
  per-flavor policies. Global carries the mode (allowlist or
  blocklist); per-flavor carries allow / deny entry deltas.
  Auto-created empty blocklist global on install — fully
  permissive by default (D134).
- **Per-server resolution.** Most-specific scope wins: flavor
  entry → global entry → global-mode default. Three-step
  deterministic algorithm (D135).
- **Storage schema (binding contract for migrations 000018 + 000019 + 000020).**
  Three live tables: `mcp_policies` (live state, with empty-
  blocklist global row seeded at install), `mcp_policy_entries`
  (live entries), `mcp_policy_audit_log` (operator-initiated
  mutations only — actor + diff). Schema documented in
  ARCHITECTURE.md "MCP Protection Policy" → "Storage schema"
  with binding-contract note (D128, D141, D142).
- **Fetch + cache contract.** Sensor fetches at `init()` and
  caches on Session for the session's lifetime; new policy
  applies at the next `session_start`. Plugin fetches at
  `SessionStart` with one-hour disk cache at
  `~/.claude/flightdeck/mcp_policy_cache.json`. Dashboard hits
  REST directly. Fail-open per Rule 28 on control-plane outage
  (D129).
- **Sensor block contract.** New typed exception
  `flightdeck.MCPPolicyBlocked`. Block path emits
  `policy_mcp_block`, flushes the event queue synchronously, then
  raises so frameworks surface the failure as a tool-call error
  (D130).
- **Three new event types.** `policy_mcp_warn`,
  `policy_mcp_block`, `mcp_server_name_changed`. The
  name-changed event is sensor-emitted observation only (NOT an
  audit-log row; the audit log records operator mutations only).
  Auto-routes through the existing `events.>` NATS catch-all
  (D131).
- **Plugin remembered decisions.** Local file at
  `~/.claude/flightdeck/remembered_mcp_decisions.json`, per-token,
  populated by Claude Code's `PermissionRequest`
  yes-and-remember. Lazy-syncs to control plane on a best-effort
  basis (D132).
- **Control-plane API surface.** Endpoints under
  `/v1/mcp-policies` for read / resolve / mutate / audit /
  metrics / templates / apply_template. Read-open / mutation-
  admin auth split per D147. Contract documented in
  ARCHITECTURE.md.
- **`helm/Makefile sync-migrations` is now a chart-render
  prerequisite.** `lint`, `template`, `install`, and `upgrade`
  targets all depend on it, so chart commands always render
  against an in-sync set of migrations. Target now `mkdir -p
  migrations/` ahead of the copy so a freshly-cloned tree (where
  the gitignored directory is absent) works on first invocation
  (D136).

### Changed

- **Migration source-of-truth refactor (D136).**
  `helm/migrations/` is no longer tracked in git; the directory
  is now a build artifact populated by `helm/Makefile
  sync-migrations` from `docker/postgres/migrations/` (the
  canonical source). Closes the "Helm migration parity backfill"
  Roadmap bullet inline. The 28 previously-committed
  `helm/migrations/*.sql` files are removed in the same commit
  that adds the `.gitignore` entry, the Makefile prerequisite
  wiring, and the migrations-configmap.yaml header documentation
  update.

### Deprecated

(none — reserved for the section)

### Decisions

- **D127** MCP server identity canonical form — URL is security
  key, name is display + tamper-evidence; HTTP / stdio canonical
  rules; sha256 hash with 0x00 separator.
- **D128** Two-scope policy storage schema — four tables
  (`mcp_policies` + entries + versions + audit log); binding
  contract for migration 000018.
- **D129** Fetch + cache contract per surface — sensor at
  `init()`, plugin at `SessionStart` with disk TTL, dashboard
  direct REST. Mid-session updates apply at next session start.
- **D130** Sensor block contract — typed
  `flightdeck.MCPPolicyBlocked` exception with synchronous flush
  before raise.
- **D131** Three new event types
  (`policy_mcp_warn` / `policy_mcp_block` /
  `mcp_server_name_changed`); name-changed is a sensor-emitted
  EventType only, not an audit-log row.
- **D132** Plugin remembered-decisions local file with lazy
  control-plane sync.
- **D133** Initial soft-launch warn-only default with
  `FLIGHTDECK_MCP_POLICY_DEFAULT` escape hatch.
  **(Superseded by D145 in step 6.8 cleanup — soft-launch
  override removed; enforcement is now live as configured.)**
- **D134** Mode lives on the global policy only; per-flavor
  carries allow / deny entry deltas. Storage CHECK enforces.
- **D135** Per-server precedence: most-specific scope wins
  (flavor → global → global-mode default).
- **D136** Migration source-of-truth refactor —
  `docker/postgres/migrations/` is canonical and tracked in git;
  `helm/migrations/` is a build artifact (gitignored) populated by
  `helm/Makefile sync-migrations` wired as a prerequisite of every
  chart-render target.
- **D138** Three locked policy templates ship with the API
  (`strict-baseline`, `permissive-dev`,
  `strict-with-common-allows`); the third carries a URL-
  maintenance warning surfaced both in the YAML file header and
  in the `description` field returned by
  `GET /v1/mcp-policies/templates`.

### Added (control-plane API)

- **Control-plane endpoints under `/v1/mcp-policies/...`**
  (kebab-plural, matching the `access-tokens` convention). Read +
  resolve (3): `GET /global`, `GET /:flavor`, `GET /resolve`.
  Write (4): `POST /:flavor`, `PUT /global`, `PUT /:flavor`,
  `DELETE /:flavor`. Audit (2): `GET /:flavor/audit-log`,
  `GET /global/audit-log`. Metrics + templates (3): `GET
  /:flavor/metrics`, `GET /templates`, `POST /:flavor/apply_template`.
  Plus `GET /v1/whoami` for dashboard role detection (D147).
- **Read-open vs mutation-admin scope split per D147.** All GETs
  accept any valid bearer token; mutations require the validator's
  `IsAdmin=true` (production admin token or `tok_admin_dev` in
  dev). The dashboard reads `/v1/whoami` once at session start and
  gates mutation CTAs accordingly.
- **Install-time seed of the empty-blocklist global policy.**
  Migration `000019_mcp_protection_policy_seed_global` writes the
  empty global row at install time per D141, closing the cold-
  boot race where api beat workers to a fresh postgres and 500'd
  every `GET /global` until manual restart. The
  `store.EnsureGlobalMCPPolicy` boot hook stays as a defensive
  idempotent retry for install paths that may run api before the
  migrator.
- **Go-side identity helper at `api/internal/mcp_identity/`**
  mirrors the Python and Node primitives. All three implementations
  (Python, JS, Go) load the same `tests/fixtures/mcp_identity_vectors.json`
  and produce byte-identical fingerprints.
- **Three policy templates** (D138) embedded via `embed.FS` from
  `api/internal/handlers/mcp_policy_templates/*.yaml`. Templates
  surface via `GET /v1/mcp-policies/templates` and apply via
  `POST :flavor/apply_template` (idempotent PUT-replace, bumps
  version, audit-log entry carries `applied_template=<name>`).

### Added (sensor enforcement)

- **Sensor-side enforcement at `ClientSession.call_tool`** (D130).
  The MCP interceptor's existing call-tool wrapper consults the
  per-session policy cache; emits `POLICY_MCP_WARN` and proceeds
  on warn decisions, emits `POLICY_MCP_BLOCK` + flushes the queue
  + raises typed `flightdeck.MCPPolicyBlocked` on block decisions.
  Frameworks surface the block as a tool-call failure in the agent
  reasoning loop. Initialize-time wrapper additionally emits
  `MCP_SERVER_NAME_CHANGED` when a known canonical URL appears
  under a new declared name (D131).
- **Three new EventType enum members** — `POLICY_MCP_WARN`,
  `POLICY_MCP_BLOCK`, `MCP_SERVER_NAME_CHANGED`. NATS subjects auto-
  routed via the existing `events.>` catch-all; the worker switch
  extends to persist them through the standard pipeline (D131).
- **`MCPPolicyCache`** at `sensor/flightdeck_sensor/core/mcp_policy.py`
  — fetches the global + flavor policies at session preflight (two
  HTTP calls alongside the existing token-policy fetch), caches the
  D135 resolution algorithm's inputs in memory for the session's
  lifetime. Refresh on `policy_update` directive applies at the next
  `session_start` so in-flight sessions keep their policy regime
  (D129).
- **`init(mcp_block_on_uncertainty=True)` kwarg** — operator failsafe
  for the cache-miss + control-plane-unreachable path. When the
  policy fetch fails AND this kwarg is true, MCP tool calls block
  with `decision_path="mode_default"` so a paranoid deployment
  doesn't fall open silently. Default is `False`; operators opt in
  per agent.
### Added (ingestion + worker)

- **Ingestion payload validation** for the three new event types
  (Rule 36). Missing `fingerprint` / `server_url` / `decision_path`
  / `policy_id` on warn / block events rejects with 400 at the API
  boundary; missing `fingerprint_old` / `fingerprint_new` /
  `name_old` / `name_new` on the name-changed event rejects with
  400.
- **Worker persistence** — the existing `event.go` switch extends
  to route `policy_mcp_warn` / `policy_mcp_block` (alongside the
  pre-existing `policy_warn` / `policy_block`) and
  `mcp_server_name_changed` (alongside the pre-existing `mcp_*`
  family). InsertEvent inserts the event_type + full payload as
  before; no schema or insert-path change.

### Added (playground demos)

- **Six new Rule 40d playground demos** at `playground/18_*` through
  `playground/23_*` (numbers 16/17 are already taken by the D126
  sub-agent demos):
  - `18_mcp_policy_warn.py` — flavor deny+warn entry; POLICY_MCP_WARN
    lands; tool call proceeds.
  - `19_mcp_policy_block.py` — flavor deny+block entry;
    POLICY_MCP_BLOCK lands; MCPPolicyBlocked raised.
  - `20_mcp_policy_block_on_uncertainty.py` — invalid api_url +
    `mcp_block_on_uncertainty=True`; block fires from the local
    failsafe with `decision_path=mode_default`,
    `scope=local_failsafe`.
  - `21_mcp_policy_blocklist.py` — global blocklist + global deny
    entry; block fires via `decision_path=global_entry`. Mutates
    the global policy; restores at end.
  - `22_mcp_policy_crewai.py` — CrewAI transitive coverage via
    `mcpadapt`. Self-skips without `ANTHROPIC_API_KEY` +
    `OPENAI_API_KEY`.
  - `23_mcp_policy_langgraph.py` — LangGraph transitive coverage
    via `langchain-mcp-adapters`. Self-skips without
    `ANTHROPIC_API_KEY`.
- **New Make targets:** `playground-mcp-policy-warn`,
  `playground-mcp-policy-block`,
  `playground-mcp-policy-block-on-uncertainty`,
  `playground-mcp-policy-blocklist`,
  `playground-mcp-policy-crewai`,
  `playground-mcp-policy-langgraph`. Each follows Rule 40a.A
  (meaningful flavor + agent_type) and 40a.B (capture_prompts=True).

### Added (plugin enforcement)

- **Plugin SessionStart MCP policy fetch + cache (D139).** The
  Claude Code plugin's `observe_cli.mjs` dispatcher branches on
  `SessionStart` to read `.mcp.json`, fingerprint each declared
  server via the step-2 identity primitive, and batch-fetch
  global + flavor policies in parallel via
  `GET /v1/mcp-policies/global` + `GET /v1/mcp-policies/{flavor}`.
  Decisions cache to `$TMPDIR/flightdeck-plugin/mcp-policy-<session_id>.json`
  for the session's lifetime. Non-`allow` decisions emit
  `policy_mcp_warn` / `policy_mcp_block` events at session boot
  for fleet visibility. Fail-open per Rule 28.
- **Plugin PreToolUse per-call gate.** `mcp__<server>__<tool>`
  calls hit the cached policy + the remembered-decisions file
  (read fresh per invocation so concurrent Claude Code sessions
  see each other's approvals in real time). The hook returns
  `{decision: "deny", reason: "..."}` for block, `{decision:
  "ask"}` for unknown-allowlist + interactive (Claude Code's
  built-in yes/no prompt), and proceeds normally for allow /
  warn / remembered-allow.
- **Plugin PostToolUse reactive de-facto-approval write (D139).**
  When an `mcp__<server>__<tool>` call succeeds AND the server
  was unknown-allowlist on this session AND no remembered
  decision exists yet for the active token: the plugin writes
  `~/.claude/flightdeck/remembered_mcp_decisions-<tokenPrefix>.json`
  AND emits `mcp_policy_user_remembered` event. The reactive
  flow is the closest functional equivalent given Claude Code's
  built-in `ask` returns yes/no only with no built-in "remember"
  affordance — documented in D139's body.
- **New event type `mcp_policy_user_remembered`** — emitted by
  the plugin (not the sensor) directly via the standard
  ingestion HTTP POST path. Ingestion validates required fields
  at the API boundary; workers project the payload onto
  `events.payload` via the existing BuildEventExtra path.
- **Two new plugin helper modules:**
  `plugin/hooks/scripts/mcp_policy.mjs` (fetch + evaluate +
  per-session cache) and
  `plugin/hooks/scripts/remembered_decisions.mjs` (per-token
  local cache with atomic temp-file + rename writes). Both ship
  zero npm dependencies — only `node:crypto`, `node:fs`,
  `node:path`, the `URL` global, and `process.env`. Imports the
  step-2 `mcp_identity.mjs` primitive for the cross-language
  fingerprint contract.
- **`Stop` hook cleanup** of the per-session policy marker file
  so `$TMPDIR/flightdeck-plugin/mcp-policy-*.json` doesn't grow
  unbounded.

### Decisions

- **D139** Plugin yes-and-remember semantics: local cache + emit
  `mcp_policy_user_remembered` event. No policy mutation. Reactive
  PreToolUse-`ask` + PostToolUse-de-facto-approval flow given
  Claude Code's `ask` is yes/no only.

### Added (dashboard surfaces)

- **MCP Protection sub-tab on the unified `/policies` page**
  (D146). Token Budget is the other sub-tab; Token Budget is the
  default on visit. `?policy=mcp` deep-links to MCP Protection.
  Within the sub-tab: shadcn `<Select>` scope picker (Global +
  per-flavor) with URL-synced active scope. Mode toggle editable
  on Global only (D134); BOU toggle editable per-scope.
- **Entry table** with search / sort / multi-select / status
  pills. Skeleton-row loaders, teaching empty-state copy
  ("Add your first allow rule to start gating this flavor").
  Empty-state quick-start link: when `entries.length === 0` AND
  no template applied this session, "Quick start: apply a
  template →" opens a dropdown of the three templates with
  one-line descriptions; apply hides the link for the rest of
  the session.
- **Add / edit dialog** with debounced (300ms) live fingerprint
  preview via `GET /v1/mcp-policies/resolve`. Three identity
  implementations remain locked (Python / Node mjs / Go); the
  dashboard reuses the server-side canonicalisation rather than
  introducing a fourth TypeScript port (Step 6 plan amendment 2).
- **Resolve preview panel** (collapsible). Renders decision +
  decision_path + scope + fingerprint.
- **Audit trail panel.** Paginated table with event_type / actor
  / date filters; expandable per-row payload JSON.
- **Tooltips lifted verbatim** from ARCHITECTURE.md sub-sections
  (identity model, mode semantics).
- **Adjacent surfaces extensions:**
  - Fleet sidebar `PolicyEvents` panel renders the four new
    MCP-policy event types with a chroma hierarchy that
    separates enforcement from FYI: amber (warn), red (block),
    purple/info (name_changed, user_remembered). No themes.css
    edit; reuses existing CSS variables (Step 6 plan
    amendment 1).
  - Investigate event-type chip picker carries dedicated chips
    for the four MCP-policy event types under their own
    collapsible "MCP POLICY" facet group. No new analytics
    dimension (Rule 25 lock).
  - SessionDrawer `MCPServersPanel` rows render the policy
    decision as inline coloured text next to the server name
    (`[server-name] · ALLOW` / `WARN` / `BLOCK` /
    `BLOCK (default)`) using the existing chroma family. The
    pill design tried twice in step 6.7 is dropped — inline
    text passes the 1-second-glance bar where the pill
    didn't.
- **New shadcn/ui Tabs primitive** at `components/ui/tabs.tsx`
  wrapping the `@radix-ui/react-tabs` dependency. Reused for
  the unified `/policies` page sub-tabs (D146).

### Changed (step 6.5)

- **Metrics endpoint time-series.** `GET /v1/mcp-policies/:flavor/metrics`
  now returns `granularity` ("hour" for `period=24h`, "day" for
  `period=7d` / `30d`) and a zero-filled `buckets` array
  alongside the existing per-server aggregates. The dashboard
  metrics panel switches from a stacked horizontal bar to a
  Recharts `LineChart` — one line per server, summed
  block + warn per bucket — with the per-server warn / block
  split rendered as a small table beneath the sparklines.
  Zero-fill via SQL `generate_series` so empty buckets ship
  through with empty `Blocks` / `Warns` arrays — sparse data
  on a security dashboard would render 3 days of nothing
  followed by a spike as a gradual ramp, which misleads.
  Pre-step-6.5 callers that read `blocks_per_server` /
  `warns_per_server` continue working unchanged.

### Added (step 6.5 playground demos)

- **`24_mcp_policy_langchain.py`** — explicit-LangChain MCP
  policy demo via `langchain-mcp-adapters`. Three back-to-back
  scenarios (warn + block + allow) with policy events asserted
  per scenario. Fills the Rule 40d coverage gap LangGraph
  (demo 23) covers transitively but not for the explicit
  LangChain `AgentExecutor` + `create_tool_calling_agent`
  invocation pattern.
- **`25_mcp_policy_llamaindex.py`** — LlamaIndex MCP policy
  demo via `llama-index-tools-mcp` (a different adapter
  package than `langchain-mcp-adapters` — independent drift
  surface). Same warn / block / allow shape. Carries an
  inline note about lazy-importing `BasicMCPClient` /
  `McpToolSpec` after `flightdeck_sensor.patch()` runs;
  llama-index's module-import time captures `stdio_client`
  before the patch otherwise.
- **`langchain>=0.3,<1`** added to sensor dev extras (was
  missing the umbrella package — only the
  `langchain-anthropic` / `langchain-openai` /
  `langchain-mcp-adapters` siblings were listed).
- **New `flightdeck_sensor.compat.crewai_mcp` module** with
  `crewai_mcp_schema_fixup()` helper. Strips
  JSON-Schema-2020-12-invalid keys from CrewAI tools'
  `args_schema` serialisation (empty `anyOf`, null `enum` /
  `items`, empty `properties` paired with empty `anyOf`) and
  infers a missing `type` from the property's default value
  when the empty `anyOf` was the previous type carrier. Mutates
  each tool's `args_schema` Pydantic class so every downstream
  consumer (CrewAI's `generate_model_description`, the LLM
  provider's tool-conversion path, raw `model_json_schema()`
  calls) sees the cleaned schema. Idempotent. Workaround for an
  upstream mcpadapt schema-generation bug; see README "Known
  framework constraints" for the operator-facing explanation
  and the Roadmap for the removal checkbox.

### Added (step 6.6 — live MCP server population + UI polish)

- **`mcp_server_attached` event type (D140).** Sensor emits
  whenever an MCP server is initialised after `session_start`,
  carrying the full fingerprint (URL canonical, name, transport,
  protocol version, version, capabilities, instructions,
  attached_at). Worker projects into `sessions.context.mcp_servers`
  via idempotent UPSERT-with-dedup keyed on `(name, server_url)`
  — no `context.mcp_servers` schema change. Closes the gap where
  the SessionDrawer's MCP SERVERS panel rendered empty for live
  in-flight sessions whose MCP servers attached after
  `session_start` (the common case for `mcpadapt`-style agents).
  Fail-open per Rule 27.
- **Live SessionDrawer re-fetch via fleet WebSocket.**
  `useFleetStore` gains a `lastEvent` field; SessionDrawer bumps
  a `revalidationKey` when an `mcp_server_attached` event arrives
  on the matching session, and `useSession` re-fetches the
  session detail. MCP SERVERS panel populates within 2-3s of an
  attach.
- **Dedicated MCP POLICY facet on Investigate.** The four
  MCP-policy event types (`policy_mcp_warn`, `policy_mcp_block`,
  `mcp_server_name_changed`, `mcp_policy_user_remembered`) split
  out of the generic POLICY facet into their own collapsible
  filter group so operators can isolate MCP-policy traffic
  without filtering it out of every other policy view.
- **Rule 40c.4 in CLAUDE.md.** Codifies the live-load Chrome
  verification pattern as a hard rule for every dashboard step.
  Mocks-passing is necessary but insufficient; surfaces must be
  opened in real Chrome against branch HEAD with the
  build SHA logged in the verification report.

### Changed (step 6.6 — MCP Policies UX polish)

- **Tab overflow.** ``Tabs`` replaced by a shadcn ``Select``
  scope picker with an "Editing scope" label and a
  ``N flavor(s) + Global`` / ``Global only — no flavor activity
  yet`` context note. Scales linearly with flavor count rather
  than horizontal-scrolling at 6+ flavors.
- **Mode toggle prominence.** ``MCPPolicyHeader`` rebuilt as two
  stacked sections — "Policy mode" header + segmented control
  + Allow-list / Block-list descriptive copy, plus a separate
  "Block on uncertainty" sub-section that's hidden entirely
  under blocklist mode (D134 only-meaningful-in-allowlist;
  hide-rather-than-grey precedent: Salesforce / Atlassian /
  Linear). Server-side BOU value persists across mode flips.
- **Form validation timing.** Entry dialog defers the red
  "URL is required" list until the operator's first submit
  attempt — opening the dialog with empty fields no longer reads
  as "the form is broken before I've typed anything".
- **Admin-token error CTAs (9 sites).** Every "Admin token
  required" error funnels through a single
  ``adminTokenError(action)`` helper in ``lib/api.ts`` that
  appends actionable localStorage instructions:
  "Set the flightdeck-access-token localStorage key in this
  browser to an admin-scoped token (DevTools → Application →
  Local Storage), then reload."
- **Audit pager hide-on-empty.** Pager skips render on the
  first-page empty state — no more "0–0 on this page" with
  greyed-out Prev/Next next to an empty card.
- **Audit empty-state hint.** "No audit log entries yet." gets
  a second muted line: "Adding an entry, changing the mode, or
  importing YAML creates an entry here."
- **Active scope styling.** Scope-picker SelectTrigger gets an
  accent left-border + font-semibold so the scope being edited
  reads as the page's primary context, not just a dropdown
  control.

### Removed (step 6.8 cleanup)

- **Version history feature (D142).** Per-PUT snapshot table
  ``mcp_policy_versions`` and the version-bump column on
  ``mcp_policies`` retire (migration 000020). Three control-plane
  endpoints removed: ``GET /:flavor/versions``,
  ``GET /:flavor/versions/:version_id``, ``GET /:flavor/diff``.
  Dashboard removes the version-list panel and diff viewer. The
  audit log carries the modification trail; reintroduction is on
  the README Roadmap.
- **Dry-run preview feature (D143).** ``POST /:flavor/dry_run``
  endpoint, store method, and the dashboard Recharts stacked-bar
  preview retire. The replay-via-``sessions.context.mcp_servers``
  binding strategy (D137) had structural unresolvable-count
  limits that didn't justify the implementation surface for v0.6.
  Operators iterate via add-entry → observe live events.
  Reintroduction on the Roadmap.
- **YAML import / export (D144).** Two endpoints removed:
  ``POST /:flavor/import``, ``GET /:flavor/export``. Dashboard
  textarea editor removed. The templates endpoints
  (``/templates``, ``/apply_template``) stay — those are server-
  owned YAML and have small surface area. Reintroduction on the
  Roadmap.
- **Soft-launch banner + override behavior (D145, supersedes
  D133).** Sensor ``apply_soft_launch`` removed; ``policy_mcp_block``
  decisions emit ``policy_mcp_block`` and raise ``MCPPolicyBlocked``
  per D130. ``FLIGHTDECK_MCP_POLICY_DEFAULT`` env var removed.
  ``would_have_blocked`` payload field removed everywhere it
  threaded (event-payload type, ingestion validation, dashboard
  renderers, swagger, tests). Dashboard ``MCPSoftLaunchBanner``
  + ``SOFT_LAUNCH_ACTIVE`` constant removed. No pre-release
  users to protect against blast-radius; enforcement is now
  live as configured.
- **Metrics panel from MCP Policies management surface.** The
  ``GET /:flavor/metrics`` endpoint and store method STAY (read-
  open per D147; analytics or future surfaces may consume); only
  the dashboard panel on the policy management screen is removed.
- **Templates as primary picker.** The 3-card grid on the policy
  management page is removed. The ``/templates`` and
  ``/apply_template`` endpoints stay. Templates surface as a
  single "Quick start: apply a template →" link in the empty
  state when ``entries.length === 0`` AND no template applied
  this session.
- **`/mcp-policies` route (D146).** Hard 404; no redirect. Pre-
  v0.6 has no users with bookmarks to break.

### Changed (step 6.8 cleanup)

- **Unified `/policies` page (D146).** Token Budget and MCP
  Protection live as sub-tabs under one route. Default tab Token
  Budget; ``?policy=mcp`` deep-links MCP Protection. The shadcn
  ``<Tabs>`` primitive added in step 6/6.5 powers the sub-tabs.
- **Read-open / mutation-admin auth split (D147).** All MCP
  policy GETs accept any authenticated bearer token; mutations
  require the validator's ``IsAdmin=true``. The previously
  aspirational "read-only vs admin-grade" designation becomes
  real — a new ``adminGate()`` middleware wraps mutations and
  returns 403 for ``IsAdmin=false`` tokens.
- **Mode toggle visual treatment.** Active option carries a
  solid background fill (var(--primary)) with white text and a
  subtle shadow; inactive options are transparent background +
  muted text. 150ms ease-out transition on background-color and
  color, no layout reflow on click. Keyboard arrow keys move
  active state. Replaces the prior text-color-only segmented-
  control.
- **MCP server policy decision rendering (SessionDrawer).** The
  pill drops in favour of inline coloured text next to the
  server name: ``[server-name] · ALLOW`` / ``WARN`` / ``BLOCK``
  / ``BLOCK (default)``. Same chroma family as before; mode-
  default rendered with reduced opacity + italic. The pill
  design failed the 1-second-glance bar in two iterations.
- **Audit transaction simplification.** Mutation transactions
  drop the version-bump and snapshot-write steps (D142).
  Five-step transaction: SELECT FOR UPDATE → UPDATE policy →
  DELETE entries → INSERT new entries → INSERT audit-log entry.

### Added (step 6.8 cleanup)

- **`GET /v1/whoami`** (D147). Returns ``{role: "admin"|"viewer",
  token_id}`` for the authenticated bearer. The dashboard calls
  this once at session start (App.tsx / auth context bootstrap),
  stores the role, and components that render mutation buttons
  gate on ``role === "admin"``. Read-open scope.
- **Viewer-mode dashboard treatment.** Mode toggle: disabled +
  tooltip ("Read-only — admin token required to change mode").
  Add Entry / row edit/delete / template apply: hidden entirely.
  The previous "Admin token required" inline error wall is gone
  because reads are open now.

### Decisions (step 6.8 cleanup)

- **D142** Drop MCP policy version history; audit log is the
  durable primitive. Migration 000020 drops the
  ``mcp_policy_versions`` table and the ``version`` column.
- **D143** Drop dry-run preview from v0.6.
- **D144** Drop YAML import/export from v0.6; UI is the canonical
  edit path. Templates endpoints stay.
- **D145** Drop soft-launch banner + override behavior.
  Supersedes D133.
- **D146** Unified ``/policies`` page (Token Budget + MCP
  Protection sub-tabs). Hard 404 on ``/mcp-policies``.
- **D147** Read-open / mutation-admin auth split for MCP policy
  endpoints. New ``GET /v1/whoami``.
  **(Superseded by D156 in post-Phase-7 cleanup — single-tier auth.
  See breaking-change note below.)**

### Added (Phase 7 — operator-actionable enrichment)

- **D148 — shared `policy_decision` block.** Every policy event
  (warn / degrade / block / mcp_warn / mcp_block /
  mcp_server_attached / mcp_server_name_changed) now carries a
  uniform `policy_decision` summary
  (`{policy_id, scope, decision, reason}`) so operators read one
  shape across the policy event family.
- **D149 — sensor-minted UUIDs + `originating_event_id` chain.**
  Sensor mints the event UUID at emission time and stamps
  `originating_event_id` on follow-on events emitted within the
  same call window. The dashboard renders an intra-session jump
  affordance from any chained event back to its origin.
- **D150 — `event_content` `tool_input` / `tool_output` columns.**
  MCP tool capture (`mcp_tool_call`, `mcp_prompt_get`) and
  LLM-side `tool_call` events now route arguments + results
  through dedicated columns instead of the LLM-prompt-style
  repurposing of `messages` / `response`. Migration 000021 adds
  the columns; sensor + plugin route to them when
  `capture_prompts=True`.
- **D151 — MCP enforcement on all server-access paths.** The
  policy enforcement that originally gated `call_tool` is now
  generalized across all six MCP paths
  (`call_tool`, `list_tools`, `read_resource`, `list_resources`,
  `get_prompt`, `list_prompts`) so a deny entry blocks every
  surface, not just the tool-call hot path. `mcp_tool_call`
  events carry an `originating_call_context` field naming
  the path.
- **D152 — session lifecycle operator-actionable enrichment.**
  `session_start` adds `sensor_version` + `interceptor_versions`
  + `policy_snapshot`. `session_end` adds the `close_reason`
  enum (`normal_exit` / `directive_shutdown` / `policy_block` /
  `orphan_timeout` / `sigkill_detected` / `unknown`),
  `policy_actions_summary`, and `last_event_id`. New
  `mcp_server_name_changed` event type detects display-name
  drift on a stable URL.
- **D153 — LLM family operator-actionable enrichment.**
  `pre_call` / `post_call` carry `estimated_via` (which estimator
  produced the token count), `policy_decision_pre` (what the
  policy would have done before the call), `provider_metadata`
  (per-provider attributes the operator wants in the timeline).
  `embeddings` carries `output_dimensions`. `llm_error` carries
  `retry_attempt` + `terminal` so retry chains read at a glance.
- **D154 — dashboard surface for operator-actionable enrichment.**
  Five new sidebar facets on Investigate (CLOSE REASON, POLICY
  EVENT TYPES, ERROR TYPES, MCP SERVER NAMES, ESTIMATED VIA)
  backed by per-session aggregate columns and a
  `GET /v1/sessions` filter expansion. `EnrichmentSummary`
  renders per-event chips for every D152/D153 field. SessionDrawer
  MCP SERVERS panel renders per-server policy decisions inline.
- **Plugin SessionEnd cache invalidation.** Plugin's `SessionEnd`
  hook now invalidates the on-disk session-id cache so the
  next interaction mints a fresh `session_id` rather than
  reusing the closed one (which the worker's closed-skip path
  silently dropped). Sub-agents from a still-live parent now
  nest correctly under the live parent in the Investigate
  swimlane instead of rendering as top-level orphans.
- **Worker `orphan_timeout` reaper.** Reconciler now closes
  `lost` sessions that have been silent past
  `FLIGHTDECK_ORPHAN_TIMEOUT_HOURS` (default 24h), stamping
  `close_reason=orphan_timeout` via a synthetic `session_end`
  event so the dashboard's CloseReason facet surfaces the
  reconciler's verdict alongside happy-path shutdowns.

### Decisions (Phase 7 enrichment)

- **D148** Shared `policy_decision` block on every policy event.
- **D149** Sensor-minted UUIDs + `originating_event_id` chain.
- **D150** `event_content` `tool_input` / `tool_output` columns;
  migration 000021.
- **D151** MCP policy enforcement on all six server-access paths.
- **D152** Session lifecycle operator-actionable enrichment +
  `close_reason` vocabulary + `mcp_server_name_changed` event.
- **D153** LLM family operator-actionable enrichment.
- **D154** Dashboard surface for operator-actionable enrichment.

### Removed (post-Phase-7 — single-tier auth + runtime token config)

- **Admin/viewer role distinction (D156 reverses D147).** The API's
  `auth.AdminRequired` middleware, `ValidationResult.IsAdmin` field,
  `adminGate` composer, `tok_admin_dev` dev shortcut, and
  `FLIGHTDECK_ADMIN_ACCESS_TOKEN` env var are gone. Every
  authenticated bearer token now has full access to every endpoint
  — both reads and mutations on MCP policies, plus
  `POST /v1/admin/reconcile-agents`. The dashboard's read-only
  banner, `useWhoamiStore`, `GET /v1/whoami` endpoint, and the
  `adminTokenError` helper are removed alongside.
- **Build-time token bake.** The hardcoded `ACCESS_TOKEN = "tok_dev"`
  constant in `dashboard/src/lib/api.ts` is gone. The dashboard now
  fetches its bearer token at runtime from `/runtime-config.json`
  via the new `lib/runtime-config.ts` bootstrap, with localStorage
  override (`flightdeck-access-token` key) for operator self-serve.
  `dashboard/public/runtime-config.json` ships with `tok_dev` for
  the dev stack; production deployers volume-mount their own file
  over `/usr/share/nginx/html/runtime-config.json`.

### Decisions (post-Phase-7)

- **D156** Single-tier auth + runtime token configuration.
  Reverses D147's read-open / mutation-admin split. Pre-v0.6 single-
  operator self-hosted deployments don't need a role tier — the
  mechanism failed its own bootstrap (fresh dashboard load → "read-
  only mode" → can't create a token without admin scope). Same
  PR adds runtime-config-driven token bootstrap so token rotation
  no longer requires a rebuild.

### Breaking changes (post-Phase-7)

- **`FLIGHTDECK_ADMIN_ACCESS_TOKEN` env var is no longer recognized.**
  Production deployers using it for emergency admin access lose that
  path. Use a regular bearer token configured via
  `/runtime-config.json` instead.
- **`tok_admin_dev` dev shortcut is gone.** Use `tok_dev` (the
  regular dev token) — every endpoint now accepts it, including the
  previously admin-gated MCP policy mutations and
  `/v1/admin/reconcile-agents`.
- **`GET /v1/whoami` endpoint removed.** Sole consumer was the
  dashboard's `useWhoamiStore` which is also removed. If a future
  identity probe is needed, it lands with a different shape designed
  for that need rather than retaining a vestigial endpoint.
- **Build-time `ACCESS_TOKEN` constant removed from
  `dashboard/src/lib/api.ts`.** Anything importing it (none in-tree
  pre-merge) needs to switch to `getAccessTokenSync()` from
  `lib/runtime-config.ts` instead.

### Fixed

- **Cold-boot 500 on `GET /v1/mcp-policies/global` after
  `make dev-reset`.** The empty-blocklist global policy row is
  now seeded by migration `000019_mcp_protection_policy_seed_global`
  per **D141**, not by the `EnsureGlobalMCPPolicy` boot hook. On a
  fresh stack postgres → workers + api came up in parallel, api's
  boot hook raced workers' migrator to a postgres without
  `mcp_policies`, the call failed silently with
  `relation "mcp_policies" does not exist`, and every subsequent
  `GET /v1/mcp-policies/global` returned 500 with
  `global policy missing; restart API to auto-create` until manual
  api restart. The migrator now owns the row; the boot hook stays
  as a defensive idempotent retry for install paths that may run
  api before the migrator (e.g. future operator-managed Helm
  charts).

### Sub-agent observability

First-class events, identity, and dashboard surfaces for sub-agent
spawn / hand-off / join across Claude Code Task subagents, CrewAI,
and LangGraph. Single PR covering sensor, plugin, ingestion,
workers, API, dashboard, integration tests, playground demos, and
docs. See **D126**. AutoGen support is on the Roadmap (LLM-call
interception is a prerequisite that does not exist yet).

### Added

- **Sensor:** conditional 6th-input identity derivation. `agent_role`
  joins the `agent_id` derivation when set; collapses to the
  existing 5-tuple when null / empty / whitespace. CrewAI Researcher
  and CrewAI Writer running on the same host land under distinct
  agent_ids; root and direct-SDK agent_ids are unchanged byte-for-
  byte from the D115 fixture vector.
- **Sensor:** two new framework interceptors —
  `interceptor/crewai.py` (context manager around
  `crewai.Agent.execute_task` / `aexecute_task`) and
  `interceptor/langgraph.py` (wraps the registered callable on
  `StateGraph.add_node`; default-on per node, narrowable via the
  opt-in regex `init(langgraph_agent_node_pattern=…)`).
  `Provider.CREWAI` / `Provider.LANGGRAPH` enum members extend
  the D125 enum.
- **Sensor:** cross-agent message capture. Child `session_start`
  carries the parent's input as `incoming_message`; child
  `session_end` carries the response back as `outgoing_message`.
  Gated by `capture_prompts`. Bodies route through the existing
  `event_content` table — small inline, large via the **D119**
  overflow path with a 2 MiB hard cap.
- **Sensor:** sub-agent emission failure surfacing. Exceptions
  inside the interceptor's context manager emit child
  `session_end` with `state=error` plus a structured error
  block following the `llm_error` taxonomy.
- **Plugin (Claude Code):** `SubagentStart` / `SubagentStop` hooks
  emit child `session_start` / `session_end` events stamped with
  `parent_session_id` and `agent_role` from hook payload.
  `SubagentStop` is the canonical child end-of-life signal;
  Task-tool `PostToolUseFailure` emits the parent's `tool_call`
  with error only and does NOT duplicate-emit a child
  `session_end` (D126 disambiguation). Crashes without a clean
  Stop fall through the existing state-revival path
  (D105 / D106).
- **Schema:** migration `000017` adds `sessions.parent_session_id`
  (uuid FK to `sessions(session_id)`) and `sessions.agent_role`
  (text). Both nullable, populated only on sub-agent sessions.
  Partial index on `parent_session_id WHERE NOT NULL`. Parallel
  migration in `helm/migrations/`.
- **Worker:** `UpsertParentStub` lazy-creates a parent stub row
  when a child arrives with an unknown `parent_session_id`,
  extending the **D106** lazy-create primitive. The FK stays
  enforced; `UpsertSession ON CONFLICT` fills in the stub's
  `"unknown"` sentinels when the real parent's `session_start`
  arrives later via the existing write-once-but-upgrade branch.
- **Ingestion / API:** new query parameters and response fields.
  `GET /v1/sessions` supports `?parent_session_id=`,
  `?agent_role=`, `?has_sub_agents=true`, `?is_sub_agent=true`
  filters; session listing rows carry `parent_session_id` and
  `agent_role` (omitempty when null).
- **Analytics:** new `agent_role` dimension joins
  `flavor` / `model` / `framework` / `host` / `agent_type` /
  `team` / `provider`. New metrics `parent_token_sum`,
  `child_token_sum`, `child_count`,
  `parent_to_first_child_latency_ms` operate over the parent /
  child relationship via recursive CTE on `parent_session_id`.
  New filters `filter_parent_session_id`, `filter_is_sub_agent`,
  `filter_has_sub_agents`. CLAUDE.md Rules 25 + 26 updated to
  match.
- **Dashboard (Fleet):** swimlane left panel renders a
  relationship pill — `→ N` for parents, `← {parent_name}` for
  children — always-on regardless of activity bucket. Click
  navigates between rows. Spawn-event Bezier connectors anchor
  per-child on the parent's spawn event circle (top / bottom by
  activity-bucket direction); 10% opacity default, 50% on hover.
  D3 stays math-only.
- **Dashboard (Fleet):** AgentTable gains ROLE column
  (agent_role pill or blank for root) and TOPOLOGY column
  (`spawns N` for parents, `child of {name}` for children).
- **Dashboard (Investigate):** TOPOLOGY facet (Has sub-agents /
  Is sub-agent), ROLE facet (auto-hides when all sessions are
  root), ROLE column between AGENT and HOSTNAME, PARENT column
  between SESSION and AGENT. URL-state round-trips.
- **Dashboard (SessionDrawer):** new SPAWNED FROM metadata field
  (children), SPAWNS metadata field (parents), role pill near
  the agent name. Conditional Sub-agents tab between Timeline
  and Prompts with two stacked sections — SPAWNED FROM
  (parent header + sibling list, top) and SUB-AGENTS (children
  list, bottom). MESSAGES sub-section per child entry rendering
  INPUT / OUTPUT preview with click-to-expand via
  `GET /v1/events/{id}/content`. Child drawer top metadata gains
  INCOMING MESSAGE / OUTGOING MESSAGE fields. Capture-off
  disabled state per Rule 21.
- **Dashboard (Analytics):** `DimensionPicker` gains `agent_role`
  option. New `ParentChildBreakdownChart` stacked-bar variant
  (one bar per parent, segments per child role). New "Sub-agent
  activity" facet on the Analytics sidebar (parity with
  Investigate TOPOLOGY).
- **Dashboard (L8 row-level failure cue):** red `AlertCircle`
  dot on Investigate session row, Fleet AgentTable row, and
  Fleet swimlane left panel when a sub-agent ends with
  `state=error`. Tooltip surfaces the exception class and first
  100 chars of the error message. Mirrors the existing
  `error_types` / `mcp_error_types` patterns.
- **Tests:** sensor unit (+30 to +50) covering identity
  derivation extension, session payload fields, two new
  interceptor modules, cross-agent message capture parity.
  Plugin Node tests (+8 to +12) covering SubagentStart /
  SubagentStop / Task prompt + response capture /
  PostToolUseFailure error path. Go tests (+30 to +55) across
  ingestion / workers / API including UpsertParentStub
  forward-reference race ordering and recursive-CTE
  correctness. Vitest (+40 to +60) covering relationship pill,
  Sub-agents tab MESSAGES sub-section, Analytics dimension
  picker, ParentChildBreakdownChart, and
  `L8-row-failure-cue.test.tsx` cross-cutting test. Integration
  (+8 to +14): `test_subagent_landing.py`,
  `test_cross_agent_messages.py`, `test_subagent_analytics.py`.
  Playwright (+11 specs × 2 themes = 22 runs): T28 to T40
  excluding the AutoGen-only T31a / T31b, T38 cross-agent
  messages, T39 analytics dimensions, T40 failure-cue.
- **Playground (Rule 40d):** extended
  `playground/14_claude_code_plugin.py` (Task subagent path +
  cross-agent message capture round-trip);
  `playground/16_subagents_crewai.py`,
  `playground/17_subagents_langgraph.py` (new). Each
  self-skips when its framework / API key is missing per the
  existing playground convention. New Make targets:
  `playground-subagents-crewai`,
  `playground-subagents-langgraph`.

### Changed

- **D100 bullet on the SubagentStart / SubagentStop hooks
  (DECISIONS.md L2616-2618)** rewritten to reflect the actual
  pre-D126 wire shape (informational `is_subagent_call=true`
  flag on the parent's `tool_call`; no child session row, no
  parent linkage). The full hook bracketing, child-session
  emission, and `parent_session_id` column land in D126, not
  D100.
- **ARCHITECTURE.md drift fixes:** repository structure tree
  hooks.json comment now lists the real seven-hook surface plus
  the two new SubagentStart / SubagentStop entries; `tests/smoke/`
  reference replaced with `tests/e2e-fixtures/` (smoke retired
  in **D124**); `is_subagent_call` description updated from
  "informational only" to describe the new
  `parent_session_id` consumption path.
- **METHODOLOGY.md** gains a "Post-implementation review" section
  codifying the five-hat audit (Python principal / Go principal /
  TypeScript & UI / Architect / QA Validation & Automation) with
  Block / Recommend / Defer categorization.
- **CLAUDE.md** gains an "Always start from latest main" rule
  under Git Discipline. CLAUDE.md Rules 25 + 26 (locked
  dimension / metric lists) extended with `agent_role` and the
  four sub-agent-aware metrics.
- **Swimlane β-grouping (D126 UX revision 2026-05-03):** child
  rows now group immediately under their parent in the Fleet
  swimlane sort, indented 28 px on the left panel and tinted via
  the new `--swimlane-row-child-bg` CSS variable (declared on
  both `.dark` and `.light` themes per Rule 15). The
  ``data-topology="child"`` attribute on the row container drives
  both the indent and a subtle 2 px `--accent` left-border accent
  via globals.css. The connector overlay (D126 § 4.3),
  relationship pills, and L8 red dot all continue to render
  unchanged. Lone agents and parents whose parent isn't visible
  keep their natural activity-bucket position.
- **Investigate parents-only default (D126 UX revision
  2026-05-03):** the Investigate listing's default scope hides
  pure children (sessions whose `parent_session_id` is set AND
  that themselves have no descendants), leaving
  parents-with-children + lone sessions in the table. Parent
  rows render a `→ N` pill in the PARENT column and expand
  inline downward on click — each child sub-row carries the full
  column set (SESSION / AGENT / ROLE / MODEL / STARTED / LAST
  SEEN / DURATION / TOKENS / STATE) at one indent level with
  the same `data-topology="child"` styling. Click on a child
  sub-row rebinds the SessionDrawer to the child's session via
  the existing `onSwitchSession` path. The TOPOLOGY facet's
  "Is sub-agent" checkbox remains the explicit override that
  flips the listing scope to children-only for cross-tree
  search; "Has sub-agents" is the implicit default state.
- **API extensions (D126 UX revision 2026-05-03):** every
  `GET /v1/sessions` row now carries a derived `child_count`
  integer field (zero on lone agents and pure children); a new
  `include_pure_children` boolean filter excludes pure children
  when explicitly false (default scope of the Investigate page),
  preserves existing behaviour when omitted. Both surfaced via
  the existing `sessions_parent_session_id_idx` partial index.
  See ARCHITECTURE.md "Sub-agent sessions" section.

### Decisions

- **D126** sub-agent observability — identity, parent linkage,
  message capture, analytics. Documents the conditional 6th-input
  identity derivation, paired `parent_session_id` / `agent_role`
  columns, the lazy-create-parent-stub forward-reference contract
  (extends D106), the per-framework attribution matrix
  (Claude Code Task plugin path + CrewAI + LangGraph; AutoGen
  on the Roadmap), the SubagentStop disambiguation, cross-agent
  message capture via the D119 overflow path, the sub-agent-aware
  analytics dimension + metrics, and the accepted properties
  (renaming creates new identity; recursive CTE cost on large
  datasets; forward-reference stub orphans).

### Phase 5 MCP first-class observability

Treats Model Context Protocol calls as a first-class event surface
alongside chat and embeddings. Single PR covering sensor, worker,
API, dashboard, plugin, integration tests, playground demos, and docs.

### Changed

- **Project layout:** ``tests/smoke/`` retired in favor of
  ``playground/`` as the single canonical Rule 40d manual-exercise
  surface (D124). Coverage unique to smoke migrated into the
  corresponding playground script as inline print + assert. New
  ``playground/14_claude_code_plugin.py`` and
  ``playground/15_bifrost.py`` cover the previously smoke-only paths.
  The reference MCP server moved to
  ``playground/_mcp_reference_server.py``; helpers consolidated to
  ``playground/_helpers.py``.
- **Make targets:** every ``smoke-*`` target removed.
  ``make playground-anthropic`` / ``-openai`` / ``-langchain`` /
  ``-langgraph`` / ``-llamaindex`` / ``-crewai`` / ``-litellm`` /
  ``-mcp`` / ``-claude-code`` / ``-bifrost`` / ``-policies`` /
  ``-all`` are the replacements.
- **Python bound:** ``sensor/pyproject.toml``
  ``requires-python = ">=3.10,<3.14"`` (was ``>=3.9``); classifier
  list dropped 3.9. The ``python_version < '3.14'`` marker on the
  ``crewai`` dev dep was redundant with the project-level bar and
  was removed. ``playground/run_all.py`` adds a top-of-file gate
  refusing to run on the wrong interpreter.
- **Single venv:** every Make target that runs Python resolves
  through ``$(PYTHON)`` (defaults to ``./sensor/.venv/bin/python``);
  CI overrides via env where ``actions/setup-python`` already pinned
  the right interpreter.
- **Sensor public API:** ``flightdeck_sensor.Provider`` enum is the
  canonical way to specify ``patch()`` targets (D125). Each member
  IS a string (``(str, Enum)`` mixin), so existing raw-string call
  shapes (``patch(providers=["anthropic"])``) keep working unchanged
  and mixed lists (``[Provider.ANTHROPIC, "openai"]``) work for
  callers mid-migration. Playground demos migrated to the enum
  form; unit / integration tests stay on raw strings as the
  backward-compat contract proof.

### Added

- **Sensor:** six MCP event types — ``mcp_tool_list``,
  ``mcp_tool_call``, ``mcp_resource_list``, ``mcp_resource_read``,
  ``mcp_prompt_list``, ``mcp_prompt_get``. The interceptor patches
  ``mcp.client.session.ClientSession`` directly, so every framework
  that mediates MCP through the official SDK (LangChain, LangGraph,
  LlamaIndex, CrewAI via mcpadapt, plus the raw mcp SDK) routes
  through one patch surface. Lean payload (D2) drops the LLM-baseline
  fields and carries only MCP-specific shape.
- **Sensor:** ``MCPServerFingerprint`` dataclass.
  ``ClientSession.initialize()`` is patched silently to capture
  name / transport / protocol_version (str | int preserved verbatim
  per Override 5) / version / capabilities / instructions and stamp
  them on the session. When session_start ships AFTER MCP init,
  ``context.mcp_servers`` carries the full fingerprint list.
- **Sensor:** structured MCP error taxonomy
  (``invalid_params`` / ``connection_closed`` / ``timeout`` /
  ``api_error`` / ``other``) populated on every failure path.
- **Sensor:** capture_prompts gates per-field MCP content with an
  8 KiB inline / 2 MiB hard-cap overflow path that reuses the
  existing event_content table for resource_read bodies.
- **Worker:** ``isMCPEventType()`` routing branch in ``Process``;
  MCP-specific extras projection in ``BuildEventExtra`` covering
  ``server_name``, ``transport``, ``count``, ``tool_name``,
  ``arguments``, ``result``, ``resource_uri``, ``content_bytes``,
  ``mime_type``, ``prompt_name``, ``rendered``, ``error``.
- **Worker:** MCP_RESOURCE_READ inline-content projection into
  ``events.payload.content`` (small bodies); has_content=true bodies
  route through the existing event_content table path.
- **API:** ``GET /v1/sessions?mcp_server=<name>`` filter (repeatable)
  backed by the JSONB EXISTS subquery on
  ``sessions.context->'mcp_servers'``. Each session row carries
  ``mcp_server_names: []string`` derived at query time.
- **Plugin (Claude Code):** ``mcp_tool_call`` emission only (D1 — the
  hook surface only sees ``mcp__<server>__<tool>`` invocations).
  ``PostToolUseFailure`` routes to ``mcp_tool_call`` with structured
  error block (``error_class=PluginToolError``). Server fingerprints
  loaded from ``.mcp.json`` + ``~/.claude.json`` and stamped on
  session_start. Sanitiser bypass for MCP arguments (D4).
- **Dashboard:** ``MCPEventDetails`` panel in the session drawer
  with accordion sections for arguments / result / rendered,
  capture-on / capture-off branches, and lazy "Load full response"
  via ``GET /v1/events/{id}/content``.
- **Dashboard:** Fleet swimlane MCP family rendering — hexagon
  clip-path circles, three colour families (cyan/green/purple)
  × two glyph variants (filled = invoked, outline = list).
- **Dashboard:** TYPE pill labels for MCP events
  (``MCP TOOL CALL`` / ``MCP TOOLS DISCOVERED`` /
  ``MCP RESOURCE READ`` / ``MCP RESOURCES DISCOVERED`` /
  ``MCP PROMPT FETCHED`` / ``MCP PROMPTS DISCOVERED``). Verbs
  (CALL / READ / FETCHED / DISCOVERED) distinguish "agent invoked"
  from "agent discovered" without the bare singular/plural-s
  ambiguity considered earlier (``MCP TOOL`` vs ``MCP TOOLS``).
  The ``MCP `` prefix carries category in the Fleet live feed
  table (D123), where badges render without the swimlane hexagon
  shape and would otherwise sit next to the non-MCP ``TOOL`` badge
  with only verb-tense disambiguation.
- **Dashboard:** inline ``MCPErrorIndicator`` (red AlertCircle, 12px,
  ``var(--event-error)``) on session-drawer event-feed rows whose
  ``event_type`` matches ``mcp_*`` AND ``payload.error`` is
  populated. aria-label format
  ``MCP call failed: <message>`` and tooltip ``Failed: <message>``
  give an operator the failure reason without expanding the row.
  See **D121** for the complete rationale + scope boundary.
- **Dashboard:** Investigate session-row red MCP error indicator —
  parallel to the existing ``error_types`` (``llm_error``) red dot
  and the cyan ``mcp_server_names`` dot. Renders when the
  session listing's new ``mcp_error_types[]`` rollup is non-empty;
  the tooltip lists every distinct ``error_type`` observed across
  the session's MCP events. Drives at-a-glance triage without
  per-session drawer opens. See **D121**.
- **API:** ``mcp_error_types: string[]`` field on every session
  listing row (correlated subquery, same shape as the existing
  ``error_types`` and ``policy_event_types`` rollups). Always
  present on the wire (empty array when no MCP event in the
  session failed). Swagger spec regenerated.
- **Dashboard:** Investigate ``MCP_SERVER`` facet (sticky position 7,
  above scalar context) sourced from
  ``sessions.context.mcp_servers`` and per-row indicator dot.
- **Dashboard:** session-drawer ``MCP SERVERS`` panel listing every
  fingerprint (name / transport / protocol_version / version /
  capabilities / instructions).
- **Tests:** ``tests/integration/test_mcp_events.py`` — 6 IT-MCP
  cases covering all six event types' wire shape, fingerprint
  persistence + ``mcp_server`` filter, content overflow round-trip,
  structured error taxonomy, MCP-only session last-seen advancement,
  and (IT-MCP-6) the new ``mcp_error_types`` listing rollup
  (deduplicated, scoped to ``mcp_*`` events, empty array on
  unaffected sessions).
- **Tests (E2E):** T25-16 (MCPErrorIndicator on the failed
  mcp_tool_call row) and T25-17 (session-row MCP error indicator)
  in ``T25-mcp-observability.spec.ts``, both running under both
  themes per Rule 40c.3. Anchored by the new
  ``mcp_tool_call_failed`` extras tag in
  ``tests/e2e-fixtures/canonical.json`` + ``seed.py``.
- **Tests (E2E):** T26 theme matrix canary
  (``T26-theme-matrix-canary.spec.ts``) — fails LOUDLY if the
  Playwright per-project ``storageState`` ever drifts out of
  agreement with ``useTheme``'s accepted values, locking in the
  fix that re-enabled actual dual-theme coverage.
- **Playground (Rule 40d):** every framework demonstrates every
  event Flightdeck emits for it — chat (sync/async/sync-stream/async-stream),
  embeddings (event emission + capture round-trip), MCP (all six
  event types + ``transport`` + ``server_name`` + arguments
  round-trip), policy (WARN/DEGRADE/BLOCK with payload-shape
  asserts), and error classification (auth-error, invalid-model).
  ``13_mcp.py`` covers the bare ``mcp`` SDK against the in-tree
  reference server (``playground/_mcp_reference_server.py``) plus
  a multi-server attribution scenario via
  ``playground/_secondary_mcp_server.py``.
  ``14_claude_code_plugin.py`` exercises the plugin's MCP-emission
  paths via synthetic ``PostToolUse`` JSON. ``15_bifrost.py``
  covers the optional bifrost gateway. Framework MCP coverage
  rides as a section inside each per-provider playground file
  (``03_langchain.py``, ``04_langgraph.py``, ``05_llamaindex.py``,
  ``06_crewai.py``); each block skips cleanly when its adapter
  isn't installed.
- **Make:** Per-script playground targets (``playground-anthropic``,
  ``-openai``, ``-langchain``, ``-langgraph``, ``-llamaindex``,
  ``-crewai``, ``-litellm``, ``-mcp``, ``-claude-code``,
  ``-bifrost``, ``-policies``) plus ``playground-all`` driving
  every script through ``run_all.py``.
- **Dashboard:** Live feed hides MCP discovery events
  (``mcp_tool_list`` / ``mcp_resource_list`` /
  ``mcp_prompt_list``) by default. A "Discovery events" toggle in
  the filter bar restores them; preference persists in
  ``localStorage`` under ``flightdeck.feed.showDiscoveryEvents``.
  The session drawer event timeline is unaffected and always shows
  the full event history. The Fleet swimlane dims discovery
  hexagons when the toggle is off (mirroring how it dims
  filter-mismatched events). See **D122**.
- **Fleet sidebar POLICY EVENTS panel** wired to live ``policy_warn``
  / ``policy_block`` / ``policy_degrade`` events from the live feed,
  mirroring the DIRECTIVE ACTIVITY section directly below it.
  Replaces the prior ``No policy events yet.`` stub that rendered
  unconditionally even though policy events have flowed through every
  other Flightdeck surface (swimlane badge, Investigate POLICY facet,
  drawer detail row) since Phase 4. Header and body hide together
  when no recent enforcement activity is in window. Each row uses
  ``getEventDetail`` for the top-line (``warn at 80% · 8,000 of
  10,000 tokens`` etc.) and the shared ``eventBadgeConfig`` cssVar
  + label for the WARN / BLOCK / DEGRADE badge — one colour family
  across every surface.

### Fixed

- **Dashboard E2E:** Playwright's per-project ``storageState`` was
  seeding ``localStorage`` with values the dashboard's ``useTheme``
  hook rejects (project labels ``neon-dark`` / ``clean-light``
  rather than the accepted ``dark`` / ``light``) AND under a key
  that didn't match ``constants.ts::THEME_STORAGE_KEY``
  (``flightdeck:theme`` with a colon vs. ``flightdeck-theme`` with
  a hyphen). Consequence: the ``clean-light`` project ran a second
  copy of the dark-theme suite for an unknown number of phases,
  silently degrading Rule 40c.3 (theme coverage). Both fixes
  shipped together; the new T26 canary makes future drift visible
  on first failed run.
- **E2E seeder (Tests):** ``tests/e2e-fixtures/seed.py`` now re-emits
  the canonical ``policy-active`` session's three enforcement events
  (``policy_warn`` / ``policy_degrade`` / ``policy_block``) at NOW-30
  / -20 / -10 s on every ``make seed-e2e`` run, parallel to the
  existing ``fresh-active`` and ``mcp-active`` re-emit branches.
  Without this, the per-session ``_session_is_complete`` idempotency
  check skipped policy_* re-emission on repeat seeds and the events
  aged out of every Fleet time-range button (max 1h) within hours of
  the first seed — leaving the new POLICY EVENTS panel without
  in-window data for T27 to assert against. The first-seed payload
  shape is unchanged, so T17's existing Investigate POLICY assertions
  cannot regress.

### Decisions

- **D117** ``ClientSession``-level patching is the canonical MCP
  patch surface across every framework adapter (the official SDK is
  the single contract that doesn't drift).
- **D118** Asymmetric coverage — Python sensor emits all six MCP
  event types; Claude Code plugin emits ``mcp_tool_call`` only
  (the hook surface is the constraint, not a design choice).
- **D119** Lean MCP wire payload — drop LLM-baseline fields from
  the wire envelope. The dashboard's MCPEventDetails component
  reads MCP-specific extras from ``events.payload`` directly.
- **D120** ``mcpadapt`` pinned in the sensor's optional
  ``[mcp-crewai]`` extras — the upstream is small and fast-moving;
  pinning lets a future upgrade be a deliberate change.
- **D121** MCP failure surfacing on event-feed rows + session-row
  rollup — deliberate two-tier surface (red AlertCircle inline
  after the badge, plus a session-listing red dot driven by the
  new ``mcp_error_types[]`` rollup). Boundaries: row-level + table-
  level only; no fleet-swimlane red hexagons (rejected for
  over-claiming at the cross-session view).
- **D122** MCP discovery event visibility — hide the three
  ``_list`` event types from Fleet's live feed and dim them in
  the swimlane by default. Toggle restores. Drawer is unaffected.
  Operational density problem solved without retracting D118
  (six-event audit-trail granularity stands).
- **Override 2** has_content=true overflow routing for
  ``MCP_RESOURCE_READ`` reuses the LLM event_content table path;
  no schema change needed.
- **Override 5** ``protocol_version`` preserved verbatim as
  ``str | int`` — the dashboard handles both at render time
  rather than coercing at the wire boundary.

---

### Agent communication coverage hardening

Closes the "we observe what we claim to observe" gap before launch.
Covers embeddings, comprehensive streaming semantics, structured LLM
errors, session-lifecycle edge cases, and the polish stack accumulated
since the agent identity model foundation (Phase 2 agents API, Phase 3
E2E foundation, admin reconciler, fleet/investigate polish, Phase 4 +
Phase 4 polish).

### Added

- **Sensor:** ``embeddings`` event type. OpenAI ``client.embeddings.create``,
  litellm ``embedding`` / ``aembedding``, LangChain ``OpenAIEmbeddings``
  transitively. Token accounting carries input tokens only; the dashboard
  renders distinctly from ``post_call`` via the EMBED badge + Database glyph.
- **Sensor:** structured ``llm_error`` events with a 14-entry taxonomy
  (``rate_limit``, ``quota_exceeded``, ``context_overflow``,
  ``content_filter``, ``invalid_request``, ``authentication``,
  ``permission``, ``not_found``, ``request_too_large``, ``api_error``,
  ``overloaded``, ``timeout``, ``stream_error``, ``other``) plus
  ``provider`` / ``http_status`` / ``provider_error_code`` / ``request_id``
  / ``retry_after`` / ``is_retryable``. Mid-stream aborts emit
  ``error_type=stream_error`` with ``partial_chunks`` / ``partial_tokens_*``.
- **Sensor:** comprehensive streaming semantics on ``post_call`` events.
  ``payload.streaming = {ttft_ms, chunk_count, inter_chunk_ms: {p50, p95,
  max}, final_outcome, abort_reason}``. Async streaming support for
  Anthropic + OpenAI (lifts the prior ``NotImplementedError``).
- **Sensor:** embeddings content capture per-framework. ``PromptContent.input``
  captures the request's ``input`` parameter (string or list of strings) when
  ``capture_prompts=True``. Round-trips through ``payload.content.input`` →
  ``event_content.input`` → ``GET /v1/events/:id/content``.
- **Sensor:** framework attribution wired at ``init()`` from
  ``FrameworkCollector``. Every event carries a bare-name ``framework``
  field (``langchain``, ``crewai``, ...). Higher-level framework wins over
  SDK transport — a LangChain pipeline routing through litellm routing
  through OpenAI reports ``framework=langchain``.
- **Sensor:** LangChain classifier accepts ``langchain_core`` alias for
  modern split-package installs (``langchain_openai`` / ``langchain_anthropic``).
- **Sensor:** ``SensorLitellm`` covers the litellm Anthropic provider path
  that previously bypassed SDK-level interception (KI21 closed).
- **Ingestion:** Phase 4 validation rules. Rejects orphan ``session_end``
  (logged + counted), ``occurred_at`` > 48h past or > 5m future,
  malformed ``session_id``, negative ``tokens_*`` (D2 / D7 / D8 / D10 / D15).
- **Ingestion:** ``dropped_events_total{reason}`` Prometheus counter
  exposed via ``/metrics`` (D14).
- **Worker:** ``event_content.input`` JSONB column (migration 000016)
  for embedding-content roundtrip.
- **Worker:** session-lifecycle hardening — ``handleSessionGuard`` revives
  stale / lost sessions on every non-``session_start`` event (D105) and
  lazy-creates session rows on first sight of an unknown ``session_id``
  (D106). 30-min lost-threshold accommodates Claude Code think-time windows.
- **API:** ``GET /v1/sessions?framework=<bare>`` matches bare-name
  attribution OR ``context.frameworks[]`` versioned strings.
- **API:** ``GET /v1/sessions`` returns ``error_types[]`` per session
  via correlated subquery; ``?error_type=<value>`` filter (repeatable).
- **API:** ``POST /v1/admin/reconcile-agents`` admin endpoint
  recomputes ``agents.total_sessions`` / ``total_tokens`` /
  ``first_seen_at`` / ``last_seen_at`` from sessions ground truth.
- **API:** ``GET /v1/agents/{id}`` endpoint backing the Investigate
  AGENT facet's identity-cache resolver chain.
- **Dashboard (Fleet):** swimlane expanded drawer covers full session
  history. ``loadExpandedSessions`` passes ``from = new Date(0).toISOString()``
  with ``EXPANDED_DRAWER_PAGE_SIZE = 25``; "Show older sessions" load-more
  button paginates; "View in Investigate →" footer deep-links to
  ``/investigate?agent_id=<uuid>``.
- **Dashboard (Fleet):** rich event rendering for ``embeddings`` (cyan
  ``--event-embeddings`` + Database glyph) and ``llm_error`` (red
  ``--event-error`` + CircleAlert glyph). Per-theme tokens.
- **Dashboard (Fleet):** orphan agents with ``total_sessions=0`` filtered
  out of the swimlane.
- **Dashboard (Investigate):** ERROR TYPE facet, URL-state
  ``?error_type=<value>``, session-row red-dot indicator on rows with
  any ``llm_error``.
- **Dashboard (Investigate):** ``<EmbeddingsContentViewer>`` distinct
  from ``PromptViewer`` — three render branches (single string, list,
  no-content); EMBED badge in event row.
- **Dashboard (Investigate):** ``llm_error`` event rendering with the
  ``<ErrorEventDetails>`` accordion (request_id, retry_after,
  is_retryable, abort_reason, partial_chunks / partial_tokens for
  stream errors).
- **Dashboard (Investigate):** streaming indicators on ``post_call``
  events — TTFT segment in detail string, ``<StreamingPill>``
  (``STREAM`` / ``ABORTED``), expanded grid with TTFT / Chunks /
  Inter-chunk / Outcome rows.
- **Dashboard (Investigate):** AGENT facet keyed on ``agent_id`` with
  ``agent_name`` display labels; ``?agent_id=<uuid>`` round-trips.
- **Tests:** Playwright E2E foundation under ``dashboard/tests/e2e/``
  with neon-dark + clean-light theme projects. Virtualized-swimlane
  resilience helpers (``bringSwimlaneRowIntoView``,
  ``bringTableRowIntoView``).
- **Tests:** new E2E specs — T14 (embeddings content capture), T15
  (streaming indicators), T16 (``llm_error`` drawer), T5b (ancient-agent
  drawer regression guard).
- **Tests:** per-framework smoke targets under ``tests/smoke/``
  (Anthropic, OpenAI, litellm, LangChain, claude-code, optional
  bifrost). Driven by ``make smoke-<framework>`` and ``make smoke-all``;
  pytest-skip when API-key env vars are missing.
- **Tests:** integration coverage for Phase 4 event shapes
  (``BuildEventExtra``, embedding promotion, framework attribution
  roundtrip, ``error_types`` listing, framework filter).

### Changed

- **Sensor:** ``extract_content`` signature gains an ``event_type``
  kwarg so providers branch on ``EMBEDDINGS`` vs ``POST_CALL``.
- **Sensor:** ``BaseClassifier.module`` accepts a tuple of aliases
  (``("langchain", "langchain_core")``).
- **Ingestion:** ``maxClockSkewPast`` widened from 24h to 48h to
  accommodate realistic retry-after-long-outage windows and the E2E
  ``aged-closed`` fixture (Q-CLOCK-SKEW decision).
- **Workers:** ``InsertEventContent`` parses ``Input json.RawMessage``;
  missing ``Messages`` defaults to ``"[]"::jsonb``.
- **API:** Swagger regenerated for the ``error_type`` filter and
  per-session ``error_types[]`` field.
- **Dashboard (theme):** font-mono consumers audited; removed global
  12px override (KI22 closed).
- **CI:** all workflow jobs opted into Node 24 (KI24 closed).

### Fixed

- **Sensor:** ``await AsyncOpenAI.chat.completions.create(stream=True)``
  raised ``TypeError: GuardedAsyncStream object can't be awaited``.
  Inline ``async def`` wrap in ``SensorCompletions.create``;
  ``GuardedAsyncStream.__aenter__`` awaits a coroutine ``_real_fn``
  return. Caught by Rule 40d smoke matrix, not unit tests.
- **Sensor:** ``capture_prompts=True`` + streaming silently dropped
  ``post_call`` events with ``Object of type AsyncStream is not JSON
  serializable``. Anthropic now calls ``response.get_final_message()``;
  ``__dict__`` fallback per-field-filters via ``json.dumps``. Caught
  by Rule 40d smoke matrix.
- **Sensor:** ``Session.record_framework`` had zero callers, so every
  event emitted ``framework=null``. Wired at ``init()`` from
  ``FrameworkCollector``. Surfaced when the embeddings work made
  attribution parity load-bearing.
- **Sensor:** mypy ``--strict`` clean.
- **Sensor:** ruff ``isort`` + dropped unused ``dataclasses.field``
  import.
- **Dashboard (Fleet):** ``buildSearchResultHref`` for agent-level
  search now routes to ``?agent_id=<uuid>`` instead of
  ``?flavor=<agent_name>`` (KI follow-up; routing path moved to
  the agent-id resolver chain).

### Removed

- **Dashboard:** Bars view mode (D075). Single-mode swimlane only.

### Breaking changes

None.

---

### Agent identity model foundation

### Added

- **Agent identity model (D115).** Every event carries a deterministic
  ``agent_id`` UUID derived from
  ``(agent_type, user, hostname, client_type, agent_name)``. A new
  ``agents`` table keys on ``agent_id``; sessions link to it via a
  new ``agent_id`` FK plus denormalized ``client_type`` /
  ``agent_name`` columns. See DECISIONS.md D115.
- **Fleet API shape (S9).** ``GET /v1/fleet`` now returns
  ``{agents: AgentSummary[], total, page, per_page, context_facets}``
  with a state rollup computed from each agent's sessions.
- **Sessions filter (S11).** ``GET /v1/sessions`` accepts
  ``?agent_id=<uuid>`` and returns ``agent_name`` / ``client_type``
  on every row.
- **Fleet view toggle.** The dashboard Fleet page gains a swimlane /
  table toggle (URL-driven via ``?view=``). Swimlane is the default
  live-activity view, relabelled to show ``agent_name`` plus a
  ``client_type`` pill.
- **Investigate AGENT facet.** The Investigate sidebar gains an
  AGENT facet keyed on ``agent_id`` with ``agent_name`` display
  labels. URL param ``?agent_id=<uuid>`` round-trips the selection.
- **Ingestion validation (D116).** ``POST /v1/events`` rejects
  events missing ``agent_id`` or with out-of-vocabulary
  ``agent_type`` / ``client_type``.

### Changed

- **D115 semantic narrowing versus D113.** Plugin ``session_id`` is
  now a uuid4 per Claude Code invocation (cached in the existing
  marker file), not a uuid5 derivation from
  ``(user, host, repo, branch)``. Stability lives in ``agent_id``.
  Same laptop across multiple repos converges to ONE agent.
- ``FlavorSummary`` (dashboard) retained but repurposed: each row
  now represents an agent (keyed on ``agent_id``) rather than a
  flavor string. The swimlane renders ``agent_name`` with a
  ``client_type`` pill instead of the raw flavor.

### Removed

- D113 ``deriveStableSessionId`` in the Claude Code plugin.
- Legacy flavor-keyed ``agents`` table; migration ``000015`` drops
  and recreates with the agent_id-keyed schema.

### Breaking changes

- **Sensor AGENT_TYPE vocabulary narrowed to
  ``{coding, production}``.** Any other value
  (``autonomous``, ``supervised``, ``batch``, ``developer``)
  raises ``ConfigurationError`` at ``flightdeck_sensor.init()``
  call time. Deployments that set ``AGENT_TYPE=supervised`` or
  ``batch`` must migrate to ``production`` (or ``coding`` for
  developer-driven smoke runs) before upgrading.
- **Plugin emits ``agent_type="coding"`` hardcoded** instead of the
  legacy ``developer``. Historical rows were normalized by
  migration ``000014``; migration ``000015`` TRUNCATEs sessions on
  upgrade so pre-v0.4.0 data is not preserved.
- **Fleet API response shape.** ``GET /v1/fleet`` no longer returns
  ``{flavors: [...]}`` with sessions nested; it returns
  ``{agents: [...]}`` with an aggregated state rollup.
- **Ingestion rejects events without the new identity fields.** Any
  third-party emitter POSTing bare ``session_id`` + ``event_type``
  payloads must start emitting ``agent_id``, ``agent_type``, and
  ``client_type``. The Python sensor and Claude Code plugin do
  this automatically.

## v0.1.0a1 (2026-04-07)

### Added

- Initial sensor package: init(), wrap(), patch(), session lifecycle,
  Anthropic and OpenAI provider support
- Ingestion API: event receipt, NATS publish, directive envelope
- Go workers: session state machine, token policy evaluation
- Query API: fleet endpoint, WebSocket stream
- Docker Compose dev environment
