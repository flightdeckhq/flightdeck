// The credentials in the command line of an MCP server.
//
// A server that is started by a command is known by its command line, and an
// argument of it can be a credential: `--header "Authorization: Bearer ..."`.
// withoutCredentials() writes `<redacted>` in the place of each, for the forms
// of a server's address that leave the process (mcp_identity.mjs).
//
// It follows one written rule (ARCHITECTURE.md, MCP Protection Policy >
// Identity model, Credentials in a command). The other two implementations are
// sensor/flightdeck_sensor/interceptor/mcp_command.py and
// api/mcpidentity/command.go; contracts/mcp_command_vectors.json holds the
// cases all three pass.
//
// Uses only Node built-ins, like the rest of the plugin.

export const REDACTED = "<redacted>";

// A reference to an environment variable: ${NAME} or ${NAME:-default}.
export const REF = String.raw`\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}`;
const REF_RE = new RegExp(REF, "g");
// One without a default, which would be a value.
const BARE_REF = String.raw`\$\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\}`;

// What the identity algorithm calls whitespace, for a character class.
const SPACE = String.raw` \t\n\v\f\r`;
const SPACE_RE = new RegExp(`[${SPACE}]`);

// These are matched in a masked text, where no reference has a character that
// means something to them.
const WORD_RE = new RegExp(`[^${SPACE}]+`, "g");
// The quote that opens a word, or what follows a "=" or a ":" in one.
const QUOTE_RE = new RegExp(String.raw`^((?:[^${SPACE}"']*[=:])?)(\\?["'])`);

const LONG_OPTION_RE = /^--[A-Za-z]/;
const SHORT_OPTION_RE = /^-[!-~]?$/;
const OPTION_RE = /^(--?)([A-Za-z_][A-Za-z0-9_.-]*)$/;
const ASSIGNMENT_RE = /^((?:--?)?)([A-Za-z_][A-Za-z0-9_.-]*)=/;
// The argument after one of these is a command line.
const COMMAND_OPTION_RE = /^(?:-[A-Za-z]*c|\/[cCkK])$/;

// The end of a name that says nothing of it: API_KEY_2.
const NAME_END = "0123456789-_.";
const NAME_PARTS_RE = /[-_.]+|(?<=[a-z0-9])(?=[A-Z])/;
const CREDENTIAL_RE = new RegExp(
  "^(?:key|auth|authorization|pass|pwd|credentials?|bearer|jwt|pat|cookie"
    + "|.*(?:token|secret|password|passwd|passphrase|apikey|accesskey|secretkey|privatekey))$",
);

const HEADER_RE = new RegExp("^[!#$%&'*+.^_`|~0-9A-Za-z-]+:" + `[${SPACE}]*`);
const PORT_RE = /^[0-9]{1,5}$/;
const BASE64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$/;
// The words of the schemes that stand before a token in a header.
const SCHEME = "bearer|basic|token|apikey";
const SCHEME_RE = new RegExp(`^(?:${SCHEME})$`, "i");
// Values that are no values but references.
const KEPT_RE = new RegExp(`^(?:(?:${SCHEME})[${SPACE}]+)?(?:${BARE_REF})+$`, "i");
const KEPT_USER_INFO_RE = new RegExp(`^(?:${BARE_REF}|:)+$`);

// A scheme and its token wherever they stand in a text.
const TOKEN_RE = new RegExp(
  String.raw`(^|[^A-Za-z0-9_-])(bearer|basic)([${SPACE}]+\\?["']?)([^${SPACE}"'\\,;{}()\[\]<>]+)`,
  "gi",
);
const URL_START_RE = /^[A-Za-z][A-Za-z0-9+.-]*:\/\//;
const SCHEME_CHARACTER_RE = /[A-Za-z0-9+.-]/;
const PORT_END_RE = /^:[0-9\0]*$/;

/**
 * A command with `<redacted>` for each credential in it, its arguments joined
 * by spaces, without the quotes of a text; null when that is the text already,
 * or when it holds no credential.
 *
 * The result read again gives itself, so a text copied from an event names the
 * server the event is about.
 *
 * @param {string|string[]} command - the program and its arguments, or a text
 *   of them
 * @param {{references: boolean}} options - `references`: a credential that is
 *   given as `${NAME}` stays, as it is no value
 * @returns {string|null}
 */
export function withoutCredentials(command, { references }) {
  let text = Array.isArray(command) ? command.join(" ") : command;
  // The arguments are read once as they are, which says where one with a space
  // in it ends.
  let result = Array.isArray(command) ? rewritten(text, command, references) : null;
  text = result ?? text;
  for (let line; (line = rewritten(text, words(text), references)) !== null; ) result = text = line;
  return result;
}

/**
 * `text`, whose arguments are `read`, as one reading writes it; null when it
 * stays or they hold no credential.
 */
function rewritten(text, read, references) {
  const line = replaced(read, references);
  const held = line.includes(REDACTED) || (references && replaced(read, false).includes(REDACTED));
  return held && line !== text ? line : null;
}

/**
 * Has the length of the text, so that a position in one is a position in the
 * other, and nothing of a reference.
 */
function mask(text) {
  return text.replace(REF_RE, (reference) => "\0".repeat(reference.length));
}

/** The arguments in a text, without the quotes around them. */
function words(text) {
  const masked = mask(text);
  const out = [];
  // A quote that nothing closes is closed nowhere after it either.
  const unclosed = new Set();
  const word = new RegExp(WORD_RE);
  for (let found; (found = word.exec(masked)); ) {
    const start = found.index;
    const [opened, before, quote] = QUOTE_RE.exec(found[0]) ?? [];
    let closed = -1;
    if (quote && !unclosed.has(quote)) {
      closed = closing(masked, quote, start + opened.length);
      if (closed < 0) unclosed.add(quote);
    }
    if (closed >= 0) {
      out.push(text.slice(start, start + before.length) + text.slice(start + opened.length, closed));
      word.lastIndex = closed + quote.length;
    } else {
      out.push(text.slice(start, start + found[0].length));
    }
  }
  return out;
}

/** Where the word that `quote` opened ends, or -1. */
function closing(text, quote, start) {
  for (let at = text.indexOf(quote, start); at >= 0; at = text.indexOf(quote, at + 1)) {
    const after = at + quote.length;
    const escaped = quote.length === 1 && text[at - 1] === "\\";
    if (!escaped && (after === text.length || SPACE_RE.test(text[after]))) return at;
  }
  return -1;
}

/** One reading of a command's arguments. */
function replaced(command, references) {
  const out = [];
  // Reversed, so that the words in an argument can be put in its place.
  const rest = command.toReversed();
  let takes = null;
  let lineFollows = false;
  while (rest.length) {
    const word = rest.pop();
    const spaced = SPACE_RE.test(word);
    const found = lineFollows && spaced ? null : find(word, isOption(word) ? null : takes);
    takes = null;
    lineFollows = false;
    if (found) {
      let { value } = found;
      let gap = "";
      if (value === "" && rest.length && !isOption(rest.at(-1))) {
        value = rest.pop();
        gap = " ";
      }
      if (rest.length && takesNext(value, found.what, rest.at(-1))) value += ` ${rest.pop()}`;
      if (value !== "" && !(references && KEPT_RE.test(value))) value = REDACTED;
      out.push(found.before + gap + value);
      continue;
    }
    if (spaced) {
      const inner = words(word);
      if (inner.length !== 1 || inner[0] !== word) {
        // One by one: a call takes only so many arguments.
        for (const one of inner.reverse()) rest.push(one);
        continue;
      }
    }
    const option = OPTION_RE.exec(word);
    if (option) takes = takenBy(option[1], option[2]);
    lineFollows = COMMAND_OPTION_RE.test(word);
    out.push(word);
  }
  return withoutTokens(withoutUrlCredentials(out.join(" "), references), references);
}

/**
 * Whether an argument is an option, and so not the value of the one before it.
 * A key can start with a "-", so what follows a single one is an option when it
 * is one character, or when it takes a credential itself.
 */
function isOption(word) {
  if (LONG_OPTION_RE.test(word) || word === "--" || SHORT_OPTION_RE.test(word)) return true;
  const option = ASSIGNMENT_RE.exec(word) ?? OPTION_RE.exec(word);
  return option !== null && option[1] === "-" && takenBy("-", option[2]) !== null;
}

/**
 * What an option of this name takes, or a variable without `dashes` holds:
 * "header", "host or header", "credential" or null.
 */
function takenBy(dashes, name) {
  if (dashes === "-" && name === "H") return "host or header";
  let end = name.length;
  while (end > 0 && NAME_END.includes(name[end - 1])) end--;
  const parts = name.slice(0, end).split(NAME_PARTS_RE).filter(Boolean);
  const last = parts.at(-1)?.toLowerCase();
  if (last === undefined || (parts.length > 1 && parts[0].toLowerCase() === "no")) return null;
  if (last === "header" || last === "headers") return "header";
  return CREDENTIAL_RE.test(last) ? "credential" : null;
}

/**
 * The credential in an argument, as { before, value, what }: what stands before
 * it there, and whose value it is. Null for an argument without one. `takes`
 * says something about it when it is an option's value.
 */
function find(word, takes) {
  if (takes === "credential") {
    if (word !== "" && !URL_START_RE.test(word)) return { before: "", value: word, what: takes };
  } else if (takes !== null) {
    const before = HEADER_RE.exec(word)?.[0];
    const value = before === undefined ? "" : word.slice(before.length);
    const port = takes === "host or header" && PORT_RE.test(value);
    if (before !== undefined && !value.startsWith("//") && !port) return { before, value, what: "header" };
  }
  const assigned = ASSIGNMENT_RE.exec(word);
  if (!assigned) return null;
  const found = find(word.slice(assigned[0].length), takenBy(assigned[1], assigned[2]));
  return found && { ...found, before: assigned[0] + found.before };
}

/** Whether a value is the word of a scheme alone, and the next argument its token. */
function takesNext(value, what, after) {
  if (!SCHEME_RE.test(value) || isOption(after)) return false;
  return what === "header" || isTokenOf(value, after);
}

/**
 * Whether `token` is what follows `scheme` outside a header. The word "basic"
 * means other things too.
 */
function isTokenOf(scheme, token) {
  const name = scheme.toLowerCase();
  if (name === "bearer") return !token.startsWith("-") && !URL_START_RE.test(token);
  return name === "basic" && BASE64_RE.test(token) && Buffer.from(token, "base64").includes(":");
}

/** Replace what follows Bearer or Basic. */
function withoutTokens(text, references) {
  let out = "";
  let at = 0;
  for (const { index, 0: all, 2: scheme, 4: token } of mask(text).matchAll(TOKEN_RE)) {
    const end = index + all.length;
    const start = end - token.length;
    const reference = KEPT_RE.test(text.slice(start, end));
    if (reference ? references : !isTokenOf(scheme, token)) continue;
    out += text.slice(at, start) + REDACTED;
    at = end;
  }
  return out + text.slice(at);
}

/** Replace the user-info, the values of the query and the fragment of every URL. */
function withoutUrlCredentials(text, references) {
  const masked = mask(text);
  let out = "";
  let at = 0;
  for (let colon; (colon = masked.indexOf("://", at)) >= 0; ) {
    const start = colon + "://".length;
    let scheme = colon;
    while (scheme > at && SCHEME_CHARACTER_RE.test(masked[scheme - 1])) scheme--;
    const word = new RegExp(WORD_RE.source, "y");
    word.lastIndex = start;
    let end = word.test(masked) ? word.lastIndex : start;
    const quote = masked[scheme - 1];
    if (quote === "'" || quote === '"') {
      const closed = masked.slice(start, end).indexOf(quote);
      if (closed >= 0) end = start + closed;
    }
    out += text.slice(at, start) + urlWithoutCredentials(text.slice(start, end), references);
    at = end;
  }
  return out + text.slice(at);
}

/** What follows the "://" of a URL. */
function urlWithoutCredentials(rest, references) {
  const masked = mask(rest);
  let path = firstOf(masked, /[/?#]/);
  let host = masked.slice(0, path).lastIndexOf("@") + 1;
  if (host === 0 && !mayEndInAPort(masked.slice(0, path))) {
    // A password that holds one of these, which ought to be escaped there.
    host = masked.lastIndexOf("@") + 1;
    path = firstOf(masked, /[/?#]/, host);
  }
  const query = firstOf(masked, /[?#]/, path);
  const fragment = firstOf(masked, /#/, query);
  const shown = (value, kept = KEPT_RE) =>
    value === "" || (references && kept.test(value)) ? value : REDACTED;

  let out = host ? `${shown(rest.slice(0, host - 1), KEPT_USER_INFO_RE)}@` : "";
  out += rest.slice(host, query);
  if (query < fragment) {
    let start = query + 1;
    const settings = masked.slice(start, fragment).split("&").map((setting) => {
      const value = start + setting.indexOf("=") + 1;
      const end = start + setting.length;
      const one = rest.slice(start, value) + shown(rest.slice(value, end));
      start = end + 1;
      return one;
    });
    out += `?${settings.join("&")}`;
  }
  if (fragment < rest.length) out += `#${shown(rest.slice(fragment + 1))}`;
  return out;
}

/**
 * Whether what follows the last colon of a masked authority can be a port, or
 * there is no colon. An IPv6 address ends in a bracket.
 */
function mayEndInAPort(authority) {
  const colon = authority.lastIndexOf(":");
  return colon < 0 || authority.endsWith("]") || PORT_END_RE.test(authority.slice(colon));
}

/** The position of the first match of `characters` from `start` on, else the text's end. */
function firstOf(text, characters, start = 0) {
  const at = text.slice(start).search(characters);
  return at < 0 ? text.length : start + at;
}
