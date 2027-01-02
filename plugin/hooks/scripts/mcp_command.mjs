// The credentials in the command line of an MCP server.
//
// A server that is started by a command is known by its command line, and an
// argument of it can be a credential: `--header "Authorization: Bearer ..."`.
// readCommand() writes `<redacted>` in the place of each, for the forms of a
// server's address that leave the process (mcp_identity.mjs).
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

// The bytes in UTF-8 that are read, of the command as it is given and as it is
// written. An MCP request waits for the rule, and a hook has ten seconds. It is the
// longest line that cmd.exe takes, and far more than a server needs.
const MAX_BYTES = 8192;

// What the identity algorithm calls whitespace, for a character class.
const SPACE = String.raw` \t\n\v\f\r`;
const SPACE_RE = new RegExp(`[${SPACE}]`);

// These are matched in a masked text, where no reference has a character that
// means something to them.
const WORD_RE = new RegExp(`[^${SPACE}]+`, "g");
// The quote that opens a word, or what follows a "=" or a ":" in one.
const QUOTE_RE = new RegExp(String.raw`^((?:[^${SPACE}"']*[=:])?)(\\?["'])`);

const LONG_OPTION_RE = /^--[A-Za-z]/;
// "-", "-p", and "-skip-verify": a key that starts with a "-" has a capital or a
// digit in it.
const SHORT_OPTION_RE = /^-(?:[!-~]|[a-z][a-z-]*)?$/;
const OPTION_RE = /^(--?)([A-Za-z_][A-Za-z0-9_.-]*)$/;
const ASSIGNMENT_RE = /((?:--?)?)([A-Za-z_][A-Za-z0-9_.-]*)=/y;

// The argument after this option is a line for a shell, and one of these programs
// is a shell. cmd.exe makes one line of all that follow "/c".
const LINE_OPTION_RE = /^(?:-[A-Za-z]*c|-[Cc]ommand)$/;
const SHELL_RE = /(?:^|[/\\])(?:sh|bash|zsh|dash|ash|ksh|fish|pwsh|powershell)(?:\.exe)?$/;
const CMD_OPTION_RE = /^\/[cCkK]$/;
// What ends a command in that line.
const CMD_SIGN_RE = /[&|]/;

// The end of a name that says nothing of it: API_KEY_2.
const NAME_END = "0123456789-_.";
const NAME_PARTS_RE = /[-_.]+|(?<=[a-z0-9])(?=[A-Z])/;
const CREDENTIAL_RE = new RegExp(
  "^(?:key|auth|authorization|pass|pwd|credentials?|bearer|jwt|pat|cookie"
    + "|.*(?:token|secret|password|passwd|passphrase|apikey|accesskey|secretkey|privatekey))$",
);

const HEADER_RE = new RegExp("[!#$%&'*+.^_`|~0-9A-Za-z-]+:" + `[${SPACE}]*`, "y");
const PORT_RE = /^[0-9]{1,5}$/;
const BASE64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$/;
// The words of the schemes that stand before a token in a header. By itself such a
// word is no credential.
const SCHEME = "bearer|basic|token|apikey";
const SCHEME_RE = new RegExp(`^(?:${SCHEME})$`, "i");
// Values that are no values but references.
const KEPT = `(?:(?:${SCHEME})[${SPACE}]+)?(?:${BARE_REF})+`;
const KEPT_RE = new RegExp(`^${KEPT}$`, "i");
// One in a line for a shell, with what ends a value there; and what follows the name
// in a reference with an empty default.
const KEPT_IN_LINE_RE = new RegExp(`${KEPT}(?:$|[${SPACE}` + String.raw`;&|()<>"',\\` + "`])|-\\}", "iy");
const KEPT_USER_INFO_RE = new RegExp(`^(?:${BARE_REF}|:)+$`);

// A scheme and its token wherever they stand in a text. A token has no "@", and
// what follows one can be a host.
const TOKEN_RE = new RegExp(
  String.raw`(^|[^A-Za-z0-9_-])(bearer|basic)([${SPACE}]+\\?["']?)([^${SPACE}"'\\,;&|` + "`" + String.raw`{}()\[\]<>@]+)`,
  "gi",
);
// In an argument that is not read: what can be a name, and what stands between it
// and its value. No rule for quotes holds there, so they count for nothing.
const NAME_RE = /(-?)([A-Za-z0-9_.-]+)/g;
const BEFORE_VALUE_RE = new RegExp(String.raw`["'\\]*[=:${SPACE}][${SPACE}"'\\]*`, "y");

// What a parser of URLs finds a host in: "https:host" is one for a browser's.
// Base64 can start with two slashes.
const URL_RE = /^(?:[a-z][a-z0-9+.-]*:\/\/|(?:https?|wss?|ftp):|file:[/\\]{2}|\/\/[a-z0-9+/]*[^a-z0-9+/=])/i;
// What such a parser leaves out: these anywhere, and controls and spaces in front.
const BREAKS_RE = /[\t\n\r]/g;
const CONTROLS_RE = /^[\0- ]+/;
const SCHEME_CHARACTER_RE = /[A-Za-z0-9+.-]/;
const PORT_END_RE = /^:[0-9\0]*$/;

// What the name of a program does not hold, as a text with a credential does.
const NO_PROGRAM_RE = /["'`=@?#&;|]/;

/** A command cannot be read. */
class UnreadError extends Error {}

/**
 * Find the credentials in a command.
 *
 * `line` is the command with `<redacted>` for each credential in it, its
 * arguments joined by spaces, without the quotes of a text; null when that is
 * the text already, or when it holds no credential. The line read again gives
 * itself, so a text copied from an event names the server the event is about.
 *
 * Without `read` the command is too long, or its credentials cannot be told from
 * the rest. Then `line` is the program with `<redacted>` for all its arguments,
 * which may be shown and names no server.
 *
 * Never throws: a hook that fails lets a call through.
 *
 * @param {string|string[]} command - the program and its arguments, or a text
 *   of them
 * @param {{references: boolean}} options - `references`: a credential that is
 *   given as `${NAME}` stays, as it is no value
 * @returns {{line: string|null, read: boolean}}
 */
export function readCommand(command, { references }) {
  try {
    return { line: withoutCredentials(command, references), read: true };
  } catch {
    return { line: withoutArguments(command), read: false };
  }
}

/** Whether a command, as readCommand() takes it, has more bytes than are read. */
export function isTooLong(command) {
  return Buffer.byteLength(textOf(command)) > MAX_BYTES;
}

/** The program, when its name holds nothing that looks like a credential. */
function withoutArguments(command) {
  const [first] = textOf(command).match(new RegExp(WORD_RE.source)) ?? [];
  return first === undefined || NO_PROGRAM_RE.test(first) ? REDACTED : `${first} ${REDACTED}`;
}

function textOf(command) {
  return Array.isArray(command) ? command.join(" ") : command;
}

function withoutCredentials(command, references) {
  if (isTooLong(command)) throw new UnreadError();
  const isText = !Array.isArray(command);
  const reader = new Reader(references, isText);
  const line = reader.line(isText ? words(command) : command);
  if (isText && !reader.held) return null;
  // What is shown and what is stored is a text. Where more would be hidden in that
  // of the arguments, or otherwise, it does not say what they are.
  if (isTooLong(line)) throw new UnreadError();
  const again = new Reader(references, true).line(words(line));
  if (again.includes(REDACTED) && again !== line) throw new UnreadError();
  return line === textOf(command) ? null : line;
}

/**
 * Has the length of the text, so that a position in one is a position in the
 * other, and nothing of a reference.
 */
function mask(text) {
  // What follows the last "}" holds none, and looking for one there takes long.
  const end = text.lastIndexOf("}") + 1;
  return text.slice(0, end).replace(REF_RE, (reference) => "\0".repeat(reference.length)) + text.slice(end);
}

/** The arguments in a text, without the quotes around them. */
function words(text) {
  const masked = mask(text);
  const out = [];
  // A quote that nothing closes is closed nowhere after it either.
  const unclosed = new Set();
  let ofShell = false;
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
      const inside = text.slice(start + opened.length, closed);
      out.push(text.slice(start, start + before.length) + (quote === '"' ? inside.replaceAll('\\"', '"') : inside));
      word.lastIndex = closed + quote.length;
    } else {
      // An address has the line of a shell without quotes.
      if (ofShell && LINE_OPTION_RE.test(out.at(-1))) word.lastIndex = text.length;
      out.push(text.slice(start, word.lastIndex));
    }
    ofShell ||= SHELL_RE.test(out.at(-1));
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

/** Reads a command's arguments. */
class Reader {
  /** Whether a credential was found, replaced or given by reference. */
  held = false;
  /** Whether the argument is in what cmd.exe makes one line of. */
  inCmd = false;

  /** `isText`: the words are a text's, which does not say where an argument ends. */
  constructor(references, isText) {
    this.references = references;
    this.isText = isText;
  }

  /** The arguments, joined, with `<redacted>` for each credential. */
  line(command) {
    const out = [];
    const rest = command.toReversed();
    let takes = null;
    let isLine = false;
    while (rest.length) {
      const word = rest.pop();
      const spaced = SPACE_RE.test(word);
      if (takes !== null && isOption(word)) takes = null;
      const found = isLine ? null : find(word, takes, spaced);
      if (found?.what === "header") {
        let { before, value } = found;
        // In a text without quotes it is the next word, or the next two.
        while (
          this.isText && !spaced && (value === "" || SCHEME_RE.test(value))
          && rest.length && mayBeAValue(rest.at(-1))
        ) {
          if (value === "") before += " ";
          value += (value && " ") + rest.pop();
        }
        out.push(before + this.shown(value));
      } else if (spaced || isLine || (found && this.isKept(found.value))) {
        if (takes !== null) this.searchValue(word, 0);
        this.search(word);
        out.push(word);
      } else if (found) out.push(found.before + this.shown(found.value));
      else out.push(this.withoutUrlCredentials(word));
      const option = OPTION_RE.exec(word);
      takes = option && takenBy(option[1], option[2]);
      isLine = LINE_OPTION_RE.test(word);
      this.inCmd ||= CMD_OPTION_RE.test(word);
    }
    const text = out.join(" ");
    this.searchTokens(text);
    this.held ||= text.includes(REDACTED);
    return text;
  }

  /** What is written for a credential. */
  shown(value, kept = KEPT_RE) {
    if (value === "" || SCHEME_RE.test(value)) return value;
    this.held = true;
    if (this.references && kept.test(value)) return value;
    // What follows it is another command.
    if (this.inCmd && CMD_SIGN_RE.test(value)) throw new UnreadError();
    return REDACTED;
  }

  /** Whether a value in a line for a shell is a reference, whatever the line goes on with. */
  isKept(text, at = 0) {
    return this.references && matchAt(KEPT_IN_LINE_RE, text, at) !== null;
  }

  /**
   * Look for a credential in an argument that is not read: a line for a shell, or
   * any text with a space in it. It is kept as it is, so it may hold none, but by
   * reference.
   */
  search(text) {
    for (const { index, 0: all, 1: dash, 2: name } of text.matchAll(NAME_RE)) {
      const takes = takenBy(dash, name);
      const between = matchAt(BEFORE_VALUE_RE, text, index + all.length);
      if (!between || (takes === null && name.toLowerCase() !== "basic")) continue;
      let at = index + all.length + between[0].length;
      if (takes !== "credential") at += matchAt(HEADER_RE, text, at)?.[0].length ?? 0;
      this.searchValue(text, at);
    }
    if (this.withoutUrlCredentials(text) !== text) throw new UnreadError();
  }

  /** The same where a credential stands, if something does. */
  searchValue(text, at) {
    if (at >= text.length) return;
    this.held = true;
    if (!this.isKept(text, at) && !(this.isText && text.startsWith(REDACTED, at))) throw new UnreadError();
  }

  /**
   * The same for what follows Bearer or Basic as an argument of its own: it can be
   * what runs, and no credential.
   */
  searchTokens(text) {
    for (const { index, 0: all, 2: scheme, 4: token } of mask(text).matchAll(TOKEN_RE)) {
      if (this.isKept(text, index + all.length - token.length)) this.held = true;
      else if (token.startsWith("\0") || isTokenOf(scheme, token)) throw new UnreadError();
    }
  }

  /** Replace the user-info, the values of the query and the fragment of every URL. */
  withoutUrlCredentials(text) {
    if (!text.includes("://")) return text;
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
      out += text.slice(at, start) + this.url(text.slice(start, end));
      at = end;
    }
    return out + text.slice(at);
  }

  /**
   * What follows the "://" of a URL. Every host that a parser can find in it
   * stays.
   */
  url(rest) {
    const masked = mask(rest);
    // A "\" ends the authority for a browser's parser and not for others.
    const authority = firstOf(masked, /[/\\?#]/);
    let out = "";
    let host = 0;
    for (let sign; (sign = masked.slice(0, authority).indexOf("@", host)) >= 0; host = sign + 1) {
      // Some take the first "@" for the end of the user-info, so each stays.
      out += `${this.shown(rest.slice(host, sign), KEPT_USER_INFO_RE)}@`;
    }
    const password = passwordStart(masked.slice(host, authority));
    let sign = -1;
    if (host < authority && masked[authority] === "\\") {
      sign = masked.slice(0, firstOf(masked, /[/?#]/, authority)).lastIndexOf("@");
    }
    // A password that holds one of these, which ought to be escaped there.
    if (sign < authority && host === 0 && password !== null) sign = masked.lastIndexOf("@");
    if (sign > authority) {
      const after = password === null ? authority : host + password;
      out += rest.slice(host, after) + this.shown(rest.slice(after, authority), KEPT_USER_INFO_RE);
      out += `${rest[authority]}${this.shown(rest.slice(authority + 1, sign), KEPT_USER_INFO_RE)}@`;
      host = sign + 1;
    }
    const query = firstOf(masked, /[?#]/, host);
    const fragment = firstOf(masked, /#/, query);
    out += rest.slice(host, query);
    for (let start = query; start < fragment; ) {
      // After the "?" or a "&".
      const next = masked.indexOf("&", start + 1);
      const end = next < 0 || next > fragment ? fragment : next;
      const equals = masked.slice(start + 1, end).indexOf("=");
      const value = start + 1 + equals + 1;
      const given = rest.slice(value, end);
      // After the "&" it is a command.
      if (this.inCmd && equals < 0 && start > query && !["", REDACTED].includes(given)) throw new UnreadError();
      out += rest.slice(start, value) + this.shown(given);
      start = end;
    }
    if (fragment < rest.length) out += `#${this.shown(rest.slice(fragment + 1))}`;
    return out;
  }
}

/**
 * Whether an argument is an option, and so not the value of the one before it.
 * A key can start with a "-", so what follows a single one is an option when it
 * is one character or small letters only, when it has a value of its own, or
 * when it takes a credential itself.
 */
function isOption(word) {
  if (!word.startsWith("-")) return false;
  if (LONG_OPTION_RE.test(word) || word === "--" || SHORT_OPTION_RE.test(word)) return true;
  let option = matchAt(ASSIGNMENT_RE, word, 0);
  // And not the end of a Base64 text.
  if (option && !["", "="].includes(word.slice(option[0].length))) return true;
  option ??= OPTION_RE.exec(word);
  return option !== null && takenBy("-", option[2]) !== null;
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
 * says something about it when it is an option's value. One with a space in it is
 * read only as such a value, or behind the "=" of an option.
 */
function find(word, takes, spaced) {
  for (let at = 0; ; ) {
    if (takes !== null && at < word.length && !isUrl(word.slice(at))) {
      if (takes === "credential") return { before: word.slice(0, at), value: word.slice(at), what: takes };
      const header = matchAt(HEADER_RE, word, at);
      if (header) {
        const end = at + header[0].length;
        const value = word.slice(end);
        if (!(takes === "host or header" && PORT_RE.test(value))) {
          return { before: word.slice(0, end), value, what: "header" };
        }
      }
    }
    // Behind the "=" of another option, or of a variable.
    const assigned = matchAt(ASSIGNMENT_RE, word, at);
    if (!assigned || (spaced && (at || !assigned[1]))) return null;
    at += assigned[0].length;
    takes = takenBy(assigned[1], assigned[2]);
  }
}

/** What a sticky pattern matches at a position. */
function matchAt(pattern, text, at) {
  pattern.lastIndex = at;
  return pattern.exec(text);
}

/** Whether a parser of URLs finds a host in a text. */
function isUrl(text) {
  return URL_RE.test(text.replace(BREAKS_RE, "").replace(CONTROLS_RE, ""));
}

/**
 * Whether an argument can be the rest of the one before it. What says where a
 * command connects or how it runs is none.
 */
function mayBeAValue(word) {
  return !word.startsWith("-") && !isUrl(word);
}

/**
 * Whether `token` is what follows `scheme` outside a header. The word "basic"
 * means other things too.
 */
function isTokenOf(scheme, token) {
  const name = scheme.toLowerCase();
  if (name === "bearer") return mayBeAValue(token);
  return name === "basic" && BASE64_RE.test(token) && Buffer.from(token, "base64").includes(":");
}

/**
 * Where a password starts in a masked authority that ends in no port, which is
 * behind the first colon after the host; else null. An IPv6 address is in
 * brackets.
 */
function passwordStart(authority) {
  const last = authority.lastIndexOf(":");
  if (last < 0 || authority.endsWith("]") || PORT_END_RE.test(authority.slice(last))) return null;
  const bracket = authority.startsWith("[") ? authority.indexOf("]") : -1;
  const first = authority.indexOf(":", bracket + 1);
  return first < 0 ? authority.length : first + 1;
}

/** The position of the first match of `characters` from `start` on, else the text's end. */
function firstOf(text, characters, start = 0) {
  const at = text.slice(start).search(characters);
  return at < 0 ? text.length : start + at;
}
