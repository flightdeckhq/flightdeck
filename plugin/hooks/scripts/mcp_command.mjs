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

// How much of a command is read, so that no argument can make the rule fail or
// take long: an MCP request waits for it, and a hook has ten seconds. What goes
// past a limit counts as a command that cannot be read.
//
// The bytes in UTF-8, of the command as it is given and as it is written: the
// longest line that cmd.exe takes, and far more than a server needs.
const MAX_BYTES = 8192;
// Command lines in an argument of a command line. Each level has to escape the
// quotes of the one inside it, so nobody writes more than two or three.
const MAX_NESTING = 4;
// How often a command is read. The last time shows that nothing is left, and
// more than one before it only take off quotes within quotes.
const MAX_READINGS = 4;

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
// The argument after one of the first is a command line for a shell, and all
// that follow one of the second are.
const COMMAND_OPTION_RE = /^(?:-[A-Za-z]*c|\/[cCkK])$/;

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
// The words of the schemes that stand before a token in a header.
const SCHEME = "bearer|basic|token|apikey";
const SCHEME_RE = new RegExp(`^(?:${SCHEME})$`, "i");
// Values that are no values but references.
const KEPT_RE = new RegExp(`^(?:(?:${SCHEME})[${SPACE}]+)?(?:${BARE_REF})+$`, "i");
const KEPT_USER_INFO_RE = new RegExp(`^(?:${BARE_REF}|:)+$`);
// The start of one that is what a command writes: $(cat key.txt).
const OUTPUT_RE = new RegExp(String.raw`^(?:(?:${SCHEME})[${SPACE}]+)?\$\([A-Za-z.~/<]`, "i");

// What can start another command within a word of a shell's command line.
const SHELL_RE = /[;&|`(]/;
const CMD_RE = /[&|]/;

// A scheme and its token wherever they stand in a text. A token has no "@", and
// what follows one can be a host.
const TOKEN_RE = new RegExp(
  String.raw`(^|[^A-Za-z0-9_-])(bearer|basic)([${SPACE}]+\\?["']?)([^${SPACE}"'\\,;&|` + "`" + String.raw`{}()\[\]<>@]+)`,
  "gi",
);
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

// What a word is to the one after it. A client knows where an argument ends, and
// there a credential does too, but for an option's value. A word that is an
// argument of its own is not hidden for the one before it: it can be what runs.
const UNKNOWN = 0; // of a text, or not the last of its argument
const ARGUMENT = 1; // an argument of its own
const LAST = 2; // the last in an argument that is read as words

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
 * Without `read` the command goes past a limit, or its credentials cannot be
 * told from the rest. Then `line` is the program with `<redacted>` for all its
 * arguments, which may be shown and names no server.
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
  let text = textOf(command);
  let result = null;
  // The arguments are read once as they are, which says where one with a space
  // in it ends.
  let given = Array.isArray(command) ? command : null;
  for (let reading = 0; reading < MAX_READINGS; reading++) {
    if (isTooLong(text)) throw new UnreadError();
    const reader = new Reader(references);
    const line = given ? reader.line(given, ARGUMENT) : reader.line(words(text), UNKNOWN);
    if (reader.held && line !== text) result = text = line;
    else if (given === null) return result;
    given = null;
  }
  throw new UnreadError();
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

/** Reads a command's arguments once. */
class Reader {
  /** Whether a credential was found, replaced or given by reference. */
  held = false;

  constructor(references) {
    this.references = references;
  }

  /**
   * The arguments, joined, with `<redacted>` for each credential. `each` is what
   * the words are: ARGUMENT or UNKNOWN.
   */
  line(command, each) {
    const out = [];
    // Where the arguments start in what is joined, when that is known.
    const starts = new Set();
    let length = 0;
    // Each with how many command lines it is in, what starts another command in
    // it when it is for a shell, and what it is to the next one. Reversed, so
    // that the words in an argument can be put in its place.
    const rest = command.map((word) => ({ word, depth: 0, shell: null, ends: each })).reverse();
    let takes = null;
    // What the option before says of this argument, and "/c" of all after it.
    let lineFor = null;
    let restFor = null;
    let ends = each;
    while (rest.length) {
      if (ends) starts.add(length);
      let { word, depth, shell } = rest.at(-1);
      ends = rest.pop().ends;
      shell = lineFor ?? shell ?? restFor;
      const spaced = SPACE_RE.test(word);
      let found = null;
      if (takes !== null && word === "") found = { before: "", value: REDACTED, what: takes };
      else if (!(lineFor && spaced)) found = find(word, takes !== null && isOption(word) ? null : takes);
      const ownLine = lineFor !== null;
      takes = lineFor = null;
      if (found) {
        let { value } = found;
        let gap = "";
        // An argument with a space in it is whole. In a text without quotes a
        // header's value is the next word, or the next two.
        if (value === "" && !spaced && rest.length && mayBeAValue(rest.at(-1).word)) {
          if (ends) throw new UnreadError();
          const next = rest.pop();
          value = next.word;
          gap = " ";
          shell ??= next.shell;
          ends = next.ends;
        }
        if (!spaced && rest.length && takesNext(value, found.what, rest.at(-1).word)) {
          if (ends) throw new UnreadError();
          const token = rest.pop();
          value += ` ${token.word}`;
          shell ??= token.shell;
          ends = token.ends;
        }
        if (value !== "" || gap !== "" || spaced) value = this.shown(value, shell) || REDACTED;
        out.push(this.withoutUrlCredentials(found.before + gap + value, shell));
        length += out.at(-1).length + 1;
        continue;
      }
      if (spaced) {
        const inner = words(word);
        if (inner.length !== 1 || inner[0] !== word) {
          if (depth === MAX_NESTING) throw new UnreadError();
          let isWhat = ends ? LAST : UNKNOWN;
          for (const one of inner.reverse()) {
            rest.push({ word: one, depth: depth + 1, shell, ends: isWhat });
            // A shell parts its line into arguments.
            isWhat = ends && ownLine ? ARGUMENT : UNKNOWN;
          }
          if (inner.length) ends = UNKNOWN; // the first of them starts where it does
          continue;
        }
      }
      const option = OPTION_RE.exec(word);
      if (option) {
        takes = takenBy(option[1], option[2]);
        const after = rest.at(-1)?.word;
        if (takes !== null && ends === LAST && after !== undefined && !isOption(after) && !isUrl(after)) {
          throw new UnreadError();
        }
      }
      if (COMMAND_OPTION_RE.test(word)) {
        if (word[0] === "/") lineFor = restFor = CMD_RE;
        else lineFor = SHELL_RE;
      }
      out.push(this.withoutUrlCredentials(word, shell));
      length += out.at(-1).length + 1;
    }
    const text = this.withoutTokens(out.join(" "), starts);
    this.held ||= text.includes(REDACTED);
    return text;
  }

  /** What is written for a credential. */
  shown(value, shell, kept = KEPT_RE) {
    if (value === "") return value;
    this.held = true;
    if (OUTPUT_RE.test(value) || (this.references && kept.test(value))) return value;
    // A part of it can be a command, and which one would not be seen.
    if (shell?.test(value)) throw new UnreadError();
    return REDACTED;
  }

  /** Replace what follows Bearer or Basic. `starts` is where an argument does. */
  withoutTokens(text, starts) {
    let out = "";
    let at = 0;
    for (const { index, 0: all, 2: scheme, 3: gap, 4: masked } of mask(text).matchAll(TOKEN_RE)) {
      const end = index + all.length;
      const start = end - masked.length;
      const token = text.slice(start, end);
      if (token === "$" && text[end] === "(") {
        this.held = true;
        continue; // what a command writes
      }
      if (KEPT_RE.test(token)) {
        this.held = true;
        if (this.references) continue;
      } else if (!isTokenOf(scheme, masked)) continue;
      for (let between = start - gap.length; starts.size && between <= start; between++) {
        if (starts.has(between)) throw new UnreadError();
      }
      out += text.slice(at, start) + REDACTED;
      at = end;
    }
    return out + text.slice(at);
  }

  /** Replace the user-info, the values of the query and the fragment of every URL. */
  withoutUrlCredentials(text, shell) {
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
      out += text.slice(at, start) + this.url(text.slice(start, end), shell);
      at = end;
    }
    return out + text.slice(at);
  }

  /**
   * What follows the "://" of a URL. Every host that a parser can find in it
   * stays.
   */
  url(rest, shell) {
    const masked = mask(rest);
    // A "\" ends the authority for a browser's parser and not for others.
    const authority = firstOf(masked, /[/\\?#]/);
    let out = "";
    let host = 0;
    for (let sign; (sign = masked.slice(0, authority).indexOf("@", host)) >= 0; host = sign + 1) {
      // Some take the first "@" for the end of the user-info, so each stays.
      out += `${this.shown(rest.slice(host, sign), shell, KEPT_USER_INFO_RE)}@`;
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
      out += rest.slice(host, after) + this.shown(rest.slice(after, authority), shell, KEPT_USER_INFO_RE);
      out += `${rest[authority]}${this.shown(rest.slice(authority + 1, sign), shell, KEPT_USER_INFO_RE)}@`;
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
      // A setting that is a word alone is a command after the "&" of a shell.
      const bare = equals < 0 && start > query;
      if (bare && shell && given !== "" && given !== REDACTED) throw new UnreadError();
      out += rest.slice(start, value) + this.shown(given, shell);
      start = end;
    }
    if (fragment < rest.length) out += `#${this.shown(rest.slice(fragment + 1), shell)}`;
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
 * says something about it when it is an option's value.
 */
function find(word, takes) {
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
    if (!assigned) return null;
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

/** Whether a value is the word of a scheme alone, and the next argument its token. */
function takesNext(value, what, after) {
  if (!SCHEME_RE.test(value) || !mayBeAValue(after)) return false;
  return what === "header" || isTokenOf(value, after);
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
