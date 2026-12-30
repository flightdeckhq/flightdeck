// What a committed Claude Code recording holds, field by field: the
// structure and usage the plugin reads, the few fields a test asserts on
// beside them, and no text of a session. fixture.mjs reduces a raw
// recording to it, and the tests hold every committed recording to it.
// README.md in tests/tools lists the same fields in words.

// ---------------------------------------------------------------------
// The texts that stay as they were. Every other one becomes a placeholder.
// ---------------------------------------------------------------------

/** The recorder's own names of its scenarios (record-scenarios.mjs), on every line it writes. */
export const SCENARIO_NAMES = [
  "bash failure and success",
  "MCP tool call",
  "sub-agent",
  "slash command",
  "interrupted command",
  "interrupted answer",
  "background move",
  "directory added",
  "attachment",
  "tagged model",
  "hand-back",
  "compaction",
  "sub-agent compaction",
  "resumed after a hand-back",
  "interrupted sub-agent",
];

/** Every prompt the recorder sends. */
export const PROMPTS = {
  bash: "Run `ls /fd-probe-does-not-exist` with the Bash tool (it fails), then run `echo recorded` with Bash. Reply with one word.",
  mcp: "Call the echo tool of the flightdeck-mcp-reference MCP server with the text hi. Reply with one word.",
  subagent:
    "Use the Agent tool to start a general-purpose sub-agent whose only job is to run `echo from-child` with the Bash tool and report the output. Then reply with one word.",
  slashCommand: "/fdprobe",
  interruptedCommand:
    "Run exactly `touch started && sleep 30` with the Bash tool, in the foreground. Then reply with one word.",
  interruptedAnswer: "Without using a tool, write a story of 2000 words about a lighthouse.",
  afterInterrupt: "Reply with the one word: resumed.",
  background: "Run exactly `sleep 10 && echo late` with the Bash tool, in the foreground. Then reply with one word.",
  oneWord: "Reply with one word.",
  anotherWord: "Reply with another word.",
  attachment: "Reply with the one word: seen.",
  tagged: "Run `echo tagged` with the Bash tool, then reply with one word.",
  beforeCompaction: "Run `echo before-compaction` with the Bash tool, then reply with one word.",
  compact: "/compact",
  afterCompaction: "Run `echo after-compaction` with the Bash tool, then reply with one word.",
  subagentCompaction:
    "Use the Agent tool once to start a general-purpose sub-agent that runs `seq 1 3000`, `seq 3001 5500` and `echo end` with the Bash tool, one call each, one after another, and reports the last line. Do nothing else. Then reply with one word.",
  foregroundSubagent:
    "Use the Agent tool to start one general-purpose sub-agent in the foreground whose only job is to run `echo from-child` with the Bash tool and report the output. Then reply with one word.",
  resumeSubagent:
    "Use the SendMessage tool to send that same sub-agent this exact message: 'What is the capital of France? Answer in plain text and end your turn.' Then wait for its answer and reply with one word.",
  interruptedSubagent:
    "Use the Agent tool to start one general-purpose sub-agent, in the foreground (run_in_background false), whose only job is to run exactly `touch started && sleep 30` with the Bash tool in the foreground. Then reply with one word.",
};

/** The other whole texts that stay, each with the test that asserts it. */
export const ASSERTED_TEXTS = [
  {
    text: "echo embedded",
    neededBy: "hook_contract_recorded: a shell command embedded in a command file fires PreSkillShellCommand",
  },
  {
    text: "echo from-command",
    neededBy: "hook_contract_recorded: the embedded command has no PreToolUse, the model's own has",
  },
  {
    text: "touch started && sleep 30",
    neededBy: "hook_contract_recorded: an interrupted command is one interrupted tool_call with its input",
  },
  {
    text: "ls /definitely_missing_dir_xyz",
    neededBy: "hook_contract: a failed tool's tool_call carries its command",
  },
  {
    text: "Exit code 2\nls: cannot access '/definitely_missing_dir_xyz': No such file or directory",
    neededBy: "hook_contract: a failed tool's error text is sent with capture on, and not with capture off",
  },
];

/**
 * How a text starts that the plugin, or a test, tells it by. That start
 * stays and what follows it becomes a placeholder. The first match counts.
 * ``kind`` limits one to the texts of that kind.
 */
export const MARKERS = [
  // transcript.mjs, subagent.mjs: the record of an interrupt. The two texts
  // Claude Code writes, then any other the plugin would take for one.
  { pattern: /^\[Request interrupted by user(?: for tool use)?\]/ },
  { pattern: /^\[Request interrupted/ },
  // subagent.mjs: the demand for a hand-back.
  { pattern: /^\[handback-send-enforce\]/ },
  // stop_failure.mjs: the failures Claude Code only names in its message,
  // and the HTTP status that leads the details of any other.
  { pattern: /^prompt is too long/i },
  // The plugin allows any number of words before "limit"; three here, on
  // purpose, so that no longer run of prose stays.
  { pattern: /^you've hit your (?:[a-z]+ ){0,3}?limit/i },
  { pattern: /^api error: usage credits required/i },
  { pattern: /^[1-5]\d\d\b/, kind: "error" },
  // hook_contract_recorded: the records of the /compact command.
  { pattern: /^<command-name>\/compact<\/command-name>/ },
];

/** What a placeholder can say was there. */
export const KINDS = ["prompt", "model text", "tool output", "Claude Code text", "error", "image data"];

// ---------------------------------------------------------------------
// The fields. A shape is one of the leaves below, a list of one shape, or
// an object of the fields that stay with the shape of each.
// ---------------------------------------------------------------------

/** An id, a name, a time, a path, a number or a flag. */
export const VALUE = { leaf: "value" };
/**
 * A text, by what it is. Where the plugin passes on a whole object (a
 * tool's input or response), its fields stay and every text in it is one
 * of ``kind``.
 */
const text = (kind) => ({ leaf: "text", kind });
/** A text of which nothing stays, not even its length. */
const EMPTIED = { leaf: "emptied" };
/** A text, or a list of content blocks. */
const content = (kind) => ({ leaf: "content", text: text(kind), blocks: [block(kind)] });

/** A content block of a turn. The plugin passes it on whole; these are the fields of it that stay. */
const block = (kind) => ({
  type: VALUE,
  text: text(kind),
  thinking: EMPTIED,
  signature: EMPTIED,
  id: VALUE,
  name: VALUE,
  input: text("model text"),
  tool_use_id: VALUE,
  is_error: VALUE,
  content: text("tool output"),
  source: { type: VALUE, media_type: VALUE, data: text("image data") },
});

const USAGE = {
  input_tokens: VALUE,
  output_tokens: VALUE,
  cache_read_input_tokens: VALUE,
  cache_creation_input_tokens: VALUE,
  cache_creation: { ephemeral_1h_input_tokens: VALUE },
  output_tokens_details: { thinking_tokens: VALUE },
  server_tool_use: { web_search_requests: VALUE, web_fetch_requests: VALUE },
  service_tier: VALUE,
  speed: VALUE,
  inference_geo: VALUE,
};

/** Any record: what it is and its place in the transcript. */
const LINK = {
  omitted: VALUE,
  type: VALUE,
  subtype: VALUE,
  uuid: VALUE,
  parentUuid: VALUE,
  logicalParentUuid: VALUE,
  sessionId: VALUE,
  promptId: VALUE,
  timestamp: VALUE,
};

/** A record that is not cut down to its link. */
const RECORD = { ...LINK, agentId: VALUE, isSidechain: VALUE, version: VALUE };

const USER = (kind) => ({
  ...RECORD,
  isMeta: VALUE,
  isCompactSummary: VALUE,
  origin: { kind: VALUE },
  toolCallEnded: VALUE,
  message: { role: VALUE, content: content(kind) },
});

const ASSISTANT = {
  ...RECORD,
  requestId: VALUE,
  requestSessionId: VALUE,
  requestedModel: VALUE,
  effort: VALUE,
  isApiErrorMessage: VALUE,
  apiError: VALUE,
  apiErrorStatus: VALUE,
  message: {
    id: VALUE,
    role: VALUE,
    model: VALUE,
    stop_reason: VALUE,
    usage: USAGE,
    content: content("model text"),
  },
};

const COMPACT_BOUNDARY = { ...RECORD, compactMetadata: { trigger: VALUE } };

/** The outcome of a call Claude Code made for itself. */
const OWN_CALL = {
  ...RECORD,
  attachment: { type: VALUE, source: VALUE, came: { requestId: VALUE, stop_reason: VALUE, usage: USAGE } },
};

/** The request of one: its model, its effort and whose conversation it was made from. */
const OWN_REQUEST = {
  ...LINK,
  attachment: {
    type: VALUE,
    source: VALUE,
    sent: { model: VALUE, output_config: { effort: VALUE }, from: { runs: [{ agentId: VALUE }] } },
  },
};

const ANY_LINK = { ...LINK, attachment: { type: VALUE } };

/** The file beside a subagent's transcript. */
export const META = { agentType: VALUE, toolUseId: VALUE, isFork: VALUE };

/**
 * The shape of a transcript record, and whether it is cut down to its link.
 * The turns, the mark of a compaction and the outcome of a call Claude Code
 * made for itself are not. The rest (the tools on offer, the user's
 * connectors, account context, the prompts of its own calls) is.
 */
export function transcriptShape(record) {
  const link = (shape) => ({ shape, omitted: true });
  const own = record.attachment?.type === "model_call";
  if (record.omitted || (record.agentId === "model-calls" && !record.attachment?.came)) {
    return link(own && record.attachment.sent ? OWN_REQUEST : ANY_LINK);
  }
  if (record.type === "assistant") return { shape: ASSISTANT };
  if (record.type === "user") {
    const typed = record.isMeta !== true && record.isCompactSummary !== true && !record.origin;
    return { shape: USER(typed ? "prompt" : "Claude Code text") };
  }
  if (record.type === "system" && record.subtype === "compact_boundary") return { shape: COMPACT_BOUNDARY };
  if (own && record.attachment.came) return { shape: OWN_CALL };
  return link(ANY_LINK);
}

// The Claude Code variables the plugin reads.
const RECORDED_ENV = new Set([
  "CLAUDECODE",
  "CLAUDE_CODE_ENTRYPOINT",
  "CLAUDE_CODE_SESSION_ATTENDED",
  "CLAUDE_CODE_CHILD_SESSION",
  "CLAUDE_CODE_SESSION_ID",
  "CLAUDE_CODE_EXECPATH",
  "CLAUDE_CODE_REMOTE",
  "CLAUDE_CODE_REMOTE_SESSION_ID",
  "CLAUDE_PLUGIN_ROOT",
  "CLAUDE_PLUGIN_DATA",
  "CLAUDE_PROJECT_DIR",
  "CLAUDE_ENV_FILE",
]);
const PLUGIN_ROOT_NAME = /^(?:.+_)?PLUGIN_ROOT$/i;

/** Whether a hook's environment variable is recorded: one of those, or any other plugin's root. */
export const isRecordedEnv = (name) => RECORDED_ENV.has(name) || PLUGIN_ROOT_NAME.test(name);

/** The payload of a hook. */
export const HOOK_INPUT = {
  // Which hook, session, subagent and prompt.
  hook_event_name: VALUE,
  event: VALUE,
  session_id: VALUE,
  prompt_id: VALUE,
  transcript_path: VALUE,
  cwd: VALUE,
  permission_mode: VALUE,
  model: VALUE,
  version: VALUE,
  source: VALUE,
  reason: VALUE,
  agent_id: VALUE,
  agent_type: VALUE,
  agent_transcript_path: VALUE,
  subagent_type: VALUE,
  subagent: VALUE,
  subagent_id: VALUE,
  id: VALUE,
  // The marks of another program that runs the plugin (host.mjs).
  cursor_version: VALUE,
  hookEventName: VALUE,
  // Tool calls.
  tool_name: VALUE,
  tool: VALUE,
  tool_use: { name: VALUE },
  tool_use_id: VALUE,
  mcp_server: { name: VALUE, source: VALUE },
  tool_input: text("model text"),
  tool_response: text("tool output"),
  duration_ms: VALUE,
  is_interrupt: VALUE,
  error: text("error"),
  error_details: text("error"),
  // Turns.
  prompt: text("prompt"),
  last_assistant_message: text("model text"),
  // What signals.mjs reports.
  trigger: VALUE,
  custom_instructions: text("prompt"),
  compact_summary: text("model text"),
  from_model: VALUE,
  to_model: VALUE,
  requested_model: VALUE,
  context_tokens: VALUE,
  prompt_cache_warm: VALUE,
  cache_ttl: VALUE,
  estimated_cache_write_usd: VALUE,
  pricing: VALUE,
  notification_type: VALUE,
  message: text("Claude Code text"),
  title: text("Claude Code text"),
  expansion_type: VALUE,
  command_name: VALUE,
  command_source: VALUE,
  command_args: text("prompt"),
  invoked_by: VALUE,
  task_id: VALUE,
  teammate_name: VALUE,
  task_subject: text("model text"),
  task_description: text("model text"),
  old_cwd: VALUE,
  new_cwd: VALUE,
  directory: VALUE,
  file_path: VALUE,
  mcp_server_name: VALUE,
  mode: VALUE,
  elicitation_id: VALUE,
  action: VALUE,
  url: text("tool output"),
  requested_schema: text("tool output"),
  content: text("prompt"),
  via: VALUE,
  // Not read by the plugin: hook_contract_recorded pins that an attached
  // image is listed, and the window of a model asked for by its tag.
  attachments: [{ type: VALUE, media_type: VALUE, file_path: VALUE }],
  context_window: { context_window_size: VALUE },
};

// What a tool failed with is a text; what a turn failed with is one of
// Claude Code's codes, which the plugin maps (stop_failure.mjs).
const STOP_FAILURE_INPUT = { ...HOOK_INPUT, error: VALUE };

/** The shape of a line of hooks.jsonl. */
export function hookShape({ env, input }) {
  const names = Object.keys(env ?? {}).filter(isRecordedEnv);
  return {
    scenario: VALUE,
    at: VALUE,
    env: Object.fromEntries(names.map((name) => [name, VALUE])),
    input: input?.hook_event_name === "StopFailure" ? STOP_FAILURE_INPUT : HOOK_INPUT,
  };
}

const TIMED_RECORD = {
  type: VALUE,
  kind: VALUE,
  blocks: [VALUE],
  interrupt_marker: VALUE,
  message_id: VALUE,
  stop_reason: VALUE,
  stamped_ms: VALUE,
  seen_ms: VALUE,
};

/** A line of timings.jsonl, which watch.mjs writes without any text. */
export const TIMING = {
  scenario: VALUE,
  hook: VALUE,
  session_id: VALUE,
  agent_id: VALUE,
  transcript: VALUE,
  started_at: VALUE,
  watched_ms: VALUE,
  before: [TIMED_RECORD],
  after: [TIMED_RECORD],
};
