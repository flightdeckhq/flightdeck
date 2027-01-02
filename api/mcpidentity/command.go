package mcpidentity

import (
	"bytes"
	"encoding/base64"
	"regexp"
	"strings"
)

// The credentials in the command line of an MCP server.
//
// A server that is started by a command is known by its command line, and an
// argument of it can be a credential: --header "Authorization: Bearer ...".
// readCommand writes <redacted> in the place of each, for the shown and the
// stored form of a command.
//
// It follows one written rule (ARCHITECTURE.md, MCP Protection Policy >
// Identity model, Credentials in a command). The other two implementations are
// sensor/flightdeck_sensor/interceptor/mcp_command.py and
// plugin/hooks/scripts/mcp_command.mjs; contracts/mcp_command_vectors.json
// holds the cases all three pass.

// redacted stands for a credential.
const redacted = "<redacted>"

// bareRef is a reference without a default, which would be a value.
const bareRef = `\$\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\}`

// maxBytes are those that are read, in UTF-8, of the command as it is given and as
// it is written. In an agent an MCP request waits for the rule, and a hook has ten
// seconds. It is the longest line that cmd.exe takes, and far more than a server
// needs.
const maxBytes = 8192

// The words of the schemes that stand before a token in a header. The classes are
// written out: (?i) also folds characters outside ASCII. By itself such a word is
// no credential.
const (
	bearerWord = `[bB][eE][aA][rR][eE][rR]`
	basicWord  = `[bB][aA][sS][iI][cC]`
	schemeWord = bearerWord + `|` + basicWord + `|[tT][oO][kK][eE][nN]|[aA][pP][iI][kK][eE][yY]`
)

// keptValue is a value that is no value but references.
const keptValue = `(?:(?:` + schemeWord + `)[ \t\n\v\f\r]+)?(?:` + bareRef + `)+`

// The first two are matched in a masked text, where no reference has a
// character that means something to them.
var (
	wordRE = regexp.MustCompile(`[^ \t\n\v\f\r]+`)
	// The quote that opens a word, or what follows a "=" or a ":" in one.
	quoteRE = regexp.MustCompile(`^((?:[^ \t\n\v\f\r"']*[=:])?)(\\?["'])`)

	longOptionRE = regexp.MustCompile(`^--[A-Za-z]`)
	// "-", "-p", and "-skip-verify": a key that starts with a "-" has a capital
	// or a digit in it.
	shortOptionRE = regexp.MustCompile(`^-(?:[!-~]|[a-z][a-z-]*)?$`)
	optionRE      = regexp.MustCompile(`^(--?)([A-Za-z_][A-Za-z0-9_.-]*)$`)
	assignmentRE  = regexp.MustCompile(`^((?:--?)?)([A-Za-z_][A-Za-z0-9_.-]*)=`)

	// The argument after this option is a line for a shell, and one of these
	// programs is a shell. cmd.exe makes one line of all that follow "/c".
	lineOptionRE = regexp.MustCompile(`^(?:-[A-Za-z]*c|-[Cc]ommand)$`)
	shellRE      = regexp.MustCompile(`(?:^|[/\\])(?:sh|bash|zsh|dash|ash|ksh|fish|pwsh|powershell)(?:\.exe)?$`)
	cmdOptionRE  = regexp.MustCompile(`^/[cCkK]$`)

	headerRE = regexp.MustCompile("^[!#$%&'*+.^_`|~0-9A-Za-z-]+:[ \\t\\n\\v\\f\\r]*")
	portRE   = regexp.MustCompile(`^[0-9]{1,5}$`)
	base64RE = regexp.MustCompile(`^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$`)
	schemeRE = regexp.MustCompile(`^(?:` + schemeWord + `)$`)
	keptRE   = regexp.MustCompile(`^` + keptValue + `$`)
	// One in a line for a shell, with what ends a value there; and what follows
	// the name in a reference with an empty default.
	keptInLineRE   = regexp.MustCompile(`^(?:` + keptValue + `(?:$|[ \t\n\v\f\r;&|()<>"',\\` + "`])|-\\})")
	keptUserInfoRE = regexp.MustCompile(`^(?:` + bareRef + `|:)+$`)

	// A scheme and its token wherever they stand in a masked text. A token has
	// no "@", and what follows one can be a host.
	tokenRE = regexp.MustCompile(`(?:^|[^A-Za-z0-9_-])(` + bearerWord + `|` + basicWord + `)[ \t\n\v\f\r]+\\?["']?` +
		`([^ \t\n\v\f\r"'\\,;&|` + "`" + `{}()\[\]<>@]+)`)

	// In an argument that is not read: what can be a name, and what stands between
	// it and its value. No rule for quotes holds there, so they count for nothing.
	nameRE        = regexp.MustCompile(`(-?)([A-Za-z0-9_.-]+)`)
	beforeValueRE = regexp.MustCompile(`^["'\\]*[=: \t\n\v\f\r][ \t\n\v\f\r"'\\]*`)

	// What a parser of URLs finds a host in: "https:host" is one for a browser's.
	// Base64 can start with two slashes.
	urlStartRE = regexp.MustCompile(`^(?:[A-Za-z][A-Za-z0-9+.-]*://` +
		`|(?:[hH][tT][tT][pP][sS]?|[wW][sS][sS]?|[fF][tT][pP]):|[fF][iI][lL][eE]:[/\\]{2}` +
		`|//[A-Za-z0-9+/]*[^A-Za-z0-9+/=])`)
	portEndRE = regexp.MustCompile(`^:[0-9\x00]*$`)
)

// urlBreaks is what a parser of URLs leaves out wherever it stands, and
// controls what it leaves out in front.
var urlBreaks = strings.NewReplacer("\t", "", "\n", "", "\r", "")

func isControlOrSpace(c rune) bool { return c <= ' ' }

// nameEnd is the end of a name that says nothing of it: API_KEY_2.
const nameEnd = "0123456789-_."

// notInAProgram is what the name of a program does not hold, as a text with a
// credential does.
const notInAProgram = "\"'`=@?#&;|"

// cmdSigns end a command in what cmd.exe makes one line of.
const cmdSigns = "&|"

var credentialWords = map[string]bool{
	"key": true, "auth": true, "authorization": true, "pass": true, "pwd": true, "credential": true,
	"credentials": true, "bearer": true, "jwt": true, "pat": true, "cookie": true,
}

var credentialEndings = []string{
	"token", "secret", "password", "passwd", "passphrase", "apikey", "accesskey", "secretkey", "privatekey",
}

// takes is what an option says about the argument after it.
type takes int

const (
	takesNothing takes = iota
	takesHeader
	takesHostOrHeader
	takesCredential
)

// reading is what the rule makes of a command.
type reading struct {
	// line is the command with <redacted> for each credential in it, its
	// arguments joined by spaces and without quotes. Without read it is the
	// program with <redacted> for all its arguments, which may be shown and
	// names no server.
	line string
	// changed is false when line is the text already, or when it holds no
	// credential.
	changed bool
	// read is false when the command is too long, or when its credentials cannot
	// be told from the rest.
	read bool
}

// errUnread says that a command cannot be read.
type errUnread struct{}

// readCommand finds the credentials in a command. With references a credential
// that is given as ${NAME} stays, as it is no value.
//
// The line read again gives itself, so a text copied from an event names the
// server the event is about.
func readCommand(command string, references bool) reading {
	return orWithoutArguments(command, func() (string, bool) {
		return withoutCredentials(command, references)
	})
}

// orWithoutArguments is what read returns, or the command without its arguments
// when read fails: nothing of them may be stored, and the sensor and the plugin,
// which let a call through on a failure, do the same.
func orWithoutArguments(command string, read func() (string, bool)) (result reading) {
	defer func() {
		if recover() != nil {
			result = reading{line: withoutArguments(command), changed: true}
		}
	}()
	line, changed := read()
	return reading{line: line, changed: changed, read: true}
}

// withoutArguments returns the program, when its name holds nothing that looks
// like a credential, and <redacted>.
func withoutArguments(command string) string {
	program := wordRE.FindString(command)
	if program == "" || strings.ContainsAny(program, notInAProgram) {
		return redacted
	}
	return program + " " + redacted
}

// hidesArguments reports whether a command is one that could not be read, with
// <redacted> for all its arguments. It is no server's.
func hidesArguments(command string) bool {
	_, arguments, _ := strings.Cut(command, " ")
	return arguments == redacted || command == redacted
}

// withoutCredentials returns a command with <redacted> for each credential in
// it. ok is false when it stays. It panics with errUnread.
//
// The API has a command as a text. A client has its arguments, and reads those.
func withoutCredentials(text string, references bool) (line string, ok bool) {
	if len(text) > maxBytes {
		panic(errUnread{})
	}
	r := reader{references: references, isText: true}
	line = r.line(words(text))
	if !r.held {
		return "", false
	}
	mustReadAgain(line, references)
	return line, line != text
}

// mustReadAgain panics when a text with <redacted> for credentials, read once more,
// has more of them, or other ones: then it does not say what the arguments are.
func mustReadAgain(line string, references bool) {
	if len(line) > maxBytes {
		panic(errUnread{})
	}
	r := reader{references: references, isText: true}
	if again := r.line(words(line)); strings.Contains(again, redacted) && again != line {
		panic(errUnread{})
	}
}

// words returns the arguments in a text, without the quotes around them.
func words(text string) []string {
	masked := maskReferences(text)
	var out []string
	// A quote that nothing closes is closed nowhere after it either.
	unclosed := map[string]bool{}
	ofShell := false
	for at := 0; ; {
		word := wordRE.FindStringIndex(masked[at:])
		if word == nil {
			return out
		}
		start, end := at+word[0], at+word[1]
		closed := -1
		opened := quoteRE.FindStringSubmatch(masked[start:end])
		if opened != nil && !unclosed[opened[2]] {
			if closed = closing(masked, opened[2], start+len(opened[0])); closed < 0 {
				unclosed[opened[2]] = true
			}
		}
		if closed >= 0 {
			inside := text[start+len(opened[0]) : closed]
			if opened[2] == `"` {
				inside = strings.ReplaceAll(inside, `\"`, `"`)
			}
			out = append(out, text[start:start+len(opened[1])]+inside)
			end = closed + len(opened[2])
		} else {
			if ofShell && lineOptionRE.MatchString(out[len(out)-1]) {
				end = len(text) // an address has the line of a shell without quotes
			}
			out = append(out, text[start:end])
		}
		ofShell = ofShell || shellRE.MatchString(out[len(out)-1])
		at = end
	}
}

// closing returns where the word that quote opened ends, or -1.
func closing(text, quote string, start int) int {
	for at := start; ; at++ {
		next := strings.Index(text[at:], quote)
		if next < 0 {
			return -1
		}
		at += next
		after := at + len(quote)
		escaped := len(quote) == 1 && text[at-1] == '\\'
		if !escaped && (after == len(text) || strings.IndexByte(whitespace, text[after]) >= 0) {
			return at
		}
	}
}

// reader reads a command's arguments.
type reader struct {
	references bool
	// isText says that they are the words of a text, which does not say where an
	// argument ends.
	isText bool
	// held is whether a credential was found, replaced or given by reference.
	held bool
	// inCmd is whether the argument is in what cmd.exe makes one line of.
	inCmd bool
}

// line returns the arguments, joined, with <redacted> for each credential.
func (r *reader) line(rest []string) string {
	var out []string
	taken, isLine := takesNothing, false
	for len(rest) > 0 {
		word := rest[0]
		rest = rest[1:]
		spaced := strings.ContainsAny(word, whitespace)
		if taken != takesNothing && isOption(word) {
			taken = takesNothing
		}
		before, value, what := "", "", takesNothing
		if !isLine {
			before, value, what = findCredential(word, taken, spaced)
		}
		switch {
		case what == takesHeader:
			// In a text without quotes it is the next word, or the next two.
			for r.isText && !spaced && (value == "" || schemeRE.MatchString(value)) &&
				len(rest) > 0 && mayBeAValue(rest[0]) {
				if value == "" {
					before += " "
				} else {
					value += " "
				}
				value += rest[0]
				rest = rest[1:]
			}
			out = append(out, before+r.shown(value, keptRE))
		case spaced || isLine || what != takesNothing && r.isKept(value):
			if taken != takesNothing {
				r.searchValue(word)
			}
			r.search(word)
			out = append(out, word)
		case what != takesNothing:
			out = append(out, before+r.shown(value, keptRE))
		default:
			out = append(out, r.withoutURLCredentials(word))
		}
		taken = takesNothing
		if option := optionRE.FindStringSubmatch(word); option != nil {
			taken = takenBy(option[1], option[2])
		}
		isLine = lineOptionRE.MatchString(word)
		r.inCmd = r.inCmd || cmdOptionRE.MatchString(word)
	}
	text := strings.Join(out, " ")
	r.searchTokens(text)
	r.held = r.held || strings.Contains(text, redacted)
	return text
}

// shown returns what is written for a credential.
func (r *reader) shown(value string, kept *regexp.Regexp) string {
	if value == "" || schemeRE.MatchString(value) {
		return value
	}
	r.held = true
	if r.references && kept.MatchString(value) {
		return value
	}
	if r.inCmd && strings.ContainsAny(value, cmdSigns) {
		panic(errUnread{}) // what follows it is another command
	}
	return redacted
}

// isKept reports whether a value in a line for a shell is a reference, whatever
// the line goes on with.
func (r *reader) isKept(text string) bool {
	return r.references && keptInLineRE.MatchString(text)
}

// search looks for a credential in an argument that is not read: a line for a
// shell, or any text with a space in it. It is kept as it is, so it may hold none,
// but by reference.
func (r *reader) search(text string) {
	for _, name := range nameRE.FindAllStringSubmatchIndex(text, -1) {
		taken := takenBy(text[name[2]:name[3]], text[name[4]:name[5]])
		rest := text[name[1]:]
		between := beforeValueRE.FindString(rest)
		if between == "" || taken == takesNothing && lower(text[name[4]:name[5]]) != "basic" {
			continue
		}
		rest = rest[len(between):]
		if taken != takesCredential {
			rest = rest[len(headerRE.FindString(rest)):]
		}
		r.searchValue(rest)
	}
	if r.withoutURLCredentials(text) != text {
		panic(errUnread{})
	}
}

// searchValue does the same where a credential stands, if something does.
func (r *reader) searchValue(text string) {
	if text == "" {
		return
	}
	r.held = true
	if !r.isKept(text) && (!r.isText || !strings.HasPrefix(text, redacted)) {
		panic(errUnread{})
	}
}

// searchTokens does the same for what follows Bearer or Basic as an argument of
// its own: it can be what runs, and no credential.
func (r *reader) searchTokens(text string) {
	masked := maskReferences(text)
	for _, match := range tokenRE.FindAllStringSubmatchIndex(masked, -1) {
		token := masked[match[4]:match[5]]
		if r.isKept(text[match[4]:]) {
			r.held = true
		} else if strings.HasPrefix(token, maskByte) || isTokenOf(masked[match[2]:match[3]], token) {
			panic(errUnread{})
		}
	}
}

// withoutURLCredentials replaces the user-info, the values of the query and the
// fragment of every URL.
func (r *reader) withoutURLCredentials(text string) string {
	if !strings.Contains(text, "://") {
		return text
	}
	masked := maskReferences(text)
	var out strings.Builder
	at := 0
	for {
		colon := strings.Index(masked[at:], "://")
		if colon < 0 {
			return out.String() + text[at:]
		}
		colon += at
		start, scheme := colon+len("://"), colon
		for scheme > at && isSchemeCharacter(masked[scheme-1]) {
			scheme--
		}
		end := firstOf(masked, whitespace, start)
		if scheme > 0 && (masked[scheme-1] == '\'' || masked[scheme-1] == '"') {
			if closed := strings.IndexByte(masked[start:end], masked[scheme-1]); closed >= 0 {
				end = start + closed
			}
		}
		out.WriteString(text[at:start] + r.url(text[start:end]))
		at = end
	}
}

func isSchemeCharacter(c byte) bool {
	return c >= 'A' && c <= 'Z' || c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '+' || c == '.' || c == '-'
}

// url reads what follows the "://" of a URL. Every host that a parser can find in
// it stays.
func (r *reader) url(rest string) string {
	masked := maskReferences(rest)
	// A "\" ends the authority for a browser's parser and not for others.
	authority := firstOf(masked, `/\?#`, 0)
	var out strings.Builder
	host := 0
	for {
		sign := strings.IndexByte(masked[host:authority], '@')
		if sign < 0 {
			break
		}
		// Some take the first "@" for the end of the user-info, so each stays.
		out.WriteString(r.shown(rest[host:host+sign], keptUserInfoRE) + "@")
		host += sign + 1
	}
	password := passwordStart(masked[host:authority])
	sign := -1
	if host < authority && strings.HasPrefix(masked[authority:], `\`) {
		sign = strings.LastIndexByte(masked[:firstOf(masked, "/?#", authority)], '@')
	}
	if sign < authority && host == 0 && password >= 0 {
		// A password that holds one of these, which ought to be escaped there.
		sign = strings.LastIndexByte(masked, '@')
	}
	if sign > authority {
		after := authority
		if password >= 0 {
			after = host + password
		}
		out.WriteString(rest[host:after] + r.shown(rest[after:authority], keptUserInfoRE))
		out.WriteString(rest[authority:authority+1] + r.shown(rest[authority+1:sign], keptUserInfoRE) + "@")
		host = sign + 1
	}
	query := firstOf(masked, "?#", host)
	fragment := firstOf(masked, "#", query)
	out.WriteString(rest[host:query])
	for start := query; start < fragment; {
		// After the "?" or a "&".
		end := firstOf(masked[:fragment], "&", start+1)
		equals := strings.IndexByte(masked[start+1:end], '=')
		value := start + 1 + equals + 1
		given := rest[value:end]
		if r.inCmd && equals < 0 && start > query && given != "" && given != redacted {
			panic(errUnread{}) // after the "&" it is a command
		}
		out.WriteString(rest[start:value] + r.shown(given, keptRE))
		start = end
	}
	if fragment < len(rest) {
		out.WriteString("#" + r.shown(rest[fragment+1:], keptRE))
	}
	return out.String()
}

// isOption reports whether an argument is an option, and so not the value of
// the one before it. A key can start with a "-", so what follows a single one
// is an option when it is one character or small letters only, when it has a
// value of its own, or when it takes a credential itself.
func isOption(word string) bool {
	if !strings.HasPrefix(word, "-") {
		return false
	}
	if longOptionRE.MatchString(word) || word == "--" || shortOptionRE.MatchString(word) {
		return true
	}
	option := assignmentRE.FindStringSubmatch(word)
	if option == nil {
		option = optionRE.FindStringSubmatch(word)
	} else if value := word[len(option[0]):]; value != "" && value != "=" {
		return true // and not the end of a Base64 text
	}
	return option != nil && takenBy("-", option[2]) != takesNothing
}

// takenBy returns what an option of this name takes, or a variable without
// dashes holds.
func takenBy(dashes, name string) takes {
	if dashes == "-" && name == "H" {
		return takesHostOrHeader
	}
	parts := nameParts(strings.TrimRight(name, nameEnd))
	if len(parts) == 0 || len(parts) > 1 && parts[0] == "no" {
		return takesNothing
	}
	last := parts[len(parts)-1]
	if last == "header" || last == "headers" {
		return takesHeader
	}
	if credentialWords[last] {
		return takesCredential
	}
	for _, ending := range credentialEndings {
		if strings.HasSuffix(last, ending) {
			return takesCredential
		}
	}
	return takesNothing
}

// nameParts returns the words of a name in lower case: they are parted by "-",
// "_" and ".", and before a capital that follows a small letter or a digit.
func nameParts(name string) []string {
	var parts []string
	start := 0
	add := func(end int) {
		if end > start {
			parts = append(parts, lower(name[start:end]))
		}
	}
	for i := 0; i < len(name); i++ {
		c := name[i]
		switch {
		case c == '-' || c == '_' || c == '.':
			add(i)
			start = i + 1
		case c >= 'A' && c <= 'Z' && i > 0 && (name[i-1] >= 'a' && name[i-1] <= 'z' || name[i-1] >= '0' && name[i-1] <= '9'):
			add(i)
			start = i
		}
	}
	add(len(name))
	return parts
}

// findCredential returns the credential in an argument, what stands before it
// there, and whose value it is: takesNothing when it holds none. taken says
// something about the argument when it is an option's value. One with a space in it
// is read only as such a value, or behind the "=" of an option.
func findCredential(word string, taken takes, spaced bool) (before, value string, what takes) {
	for at := 0; ; {
		rest := word[at:]
		if taken != takesNothing && rest != "" && !isURL(rest) {
			if taken == takesCredential {
				return word[:at], rest, takesCredential
			}
			if header := headerRE.FindString(rest); header != "" {
				value := rest[len(header):]
				if taken != takesHostOrHeader || !portRE.MatchString(value) {
					return word[:at+len(header)], value, takesHeader
				}
			}
		}
		// Behind the "=" of another option, or of a variable.
		assigned := assignmentRE.FindStringSubmatch(rest)
		if assigned == nil || spaced && (at > 0 || assigned[1] == "") {
			return "", "", takesNothing
		}
		at += len(assigned[0])
		taken = takenBy(assigned[1], assigned[2])
	}
}

// isURL reports whether a parser of URLs finds a host in a text.
func isURL(text string) bool {
	return urlStartRE.MatchString(strings.TrimLeftFunc(urlBreaks.Replace(text), isControlOrSpace))
}

// mayBeAValue reports whether an argument can be the rest of the one before it.
// What says where a command connects or how it runs is none.
func mayBeAValue(word string) bool {
	return !strings.HasPrefix(word, "-") && !isURL(word)
}

// isTokenOf reports whether token is what follows scheme outside a header. The
// word "basic" means other things too.
func isTokenOf(scheme, token string) bool {
	switch lower(scheme) {
	case "bearer":
		return mayBeAValue(token)
	case "basic":
		if !base64RE.MatchString(token) {
			return false
		}
		decoded, err := base64.StdEncoding.DecodeString(token)
		return err == nil && bytes.IndexByte(decoded, ':') >= 0
	}
	return false
}

// passwordStart returns where a password starts in a masked authority that ends
// in no port, which is behind the first colon after the host; else -1. An IPv6
// address is in brackets.
func passwordStart(authority string) int {
	last := strings.LastIndexByte(authority, ':')
	if last < 0 || strings.HasSuffix(authority, "]") || portEndRE.MatchString(authority[last:]) {
		return -1
	}
	host := 0
	if strings.HasPrefix(authority, "[") {
		host = strings.IndexByte(authority, ']') + 1
	}
	if first := strings.IndexByte(authority[host:], ':'); first >= 0 {
		return host + first + 1
	}
	return len(authority)
}

// firstOf returns the position of the first of characters from start on, else
// the text's end.
func firstOf(text, characters string, start int) int {
	if at := strings.IndexAny(text[start:], characters); at >= 0 {
		return start + at
	}
	return len(text)
}
