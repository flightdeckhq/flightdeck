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

// How much of a command is read, so that no argument can make the rule fail or
// take long: in an agent an MCP request waits for it. What goes past a limit
// counts as a command that cannot be read.
const (
	// maxBytes are those of the command as it is given and as it is written:
	// the longest line that cmd.exe takes, and far more than a server needs.
	maxBytes = 8192
	// maxNesting are the command lines in an argument of a command line. Each
	// level has to escape the quotes of the one inside it, so nobody writes
	// more than two or three.
	maxNesting = 4
	// maxReadings is how often a command is read. The last time shows that
	// nothing is left, and more than one before it only take off quotes within
	// quotes.
	maxReadings = 4
)

// The words of the schemes that stand before a token in a header. The classes
// are written out: (?i) also folds characters outside ASCII.
const (
	bearerWord = `[bB][eE][aA][rR][eE][rR]`
	basicWord  = `[bB][aA][sS][iI][cC]`
	schemeWord = bearerWord + `|` + basicWord + `|[tT][oO][kK][eE][nN]|[aA][pP][iI][kK][eE][yY]`
)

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
	// The argument after one of the first is a command line for a shell, and all
	// that follow one of the second are.
	commandOptionRE = regexp.MustCompile(`^(?:-[A-Za-z]*c|/[cCkK])$`)

	headerRE = regexp.MustCompile("^[!#$%&'*+.^_`|~0-9A-Za-z-]+:[ \\t\\n\\v\\f\\r]*")
	portRE   = regexp.MustCompile(`^[0-9]{1,5}$`)
	base64RE = regexp.MustCompile(`^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$`)
	schemeRE = regexp.MustCompile(`^(?:` + schemeWord + `)$`)
	// Values that are no values but references.
	keptRE         = regexp.MustCompile(`^(?:(?:` + schemeWord + `)[ \t\n\v\f\r]+)?(?:` + bareRef + `)+$`)
	keptUserInfoRE = regexp.MustCompile(`^(?:` + bareRef + `|:)+$`)
	// The start of one that is what a command writes: $(cat key.txt).
	outputRE = regexp.MustCompile(`^(?:(?:` + schemeWord + `)[ \t\n\v\f\r]+)?\$\([A-Za-z.~/<]`)

	// A scheme and its token wherever they stand in a masked text. A token has
	// no "@", and what follows one can be a host.
	tokenRE = regexp.MustCompile(`(?:^|[^A-Za-z0-9_-])(` + bearerWord + `|` + basicWord + `)[ \t\n\v\f\r]+\\?["']?` +
		`([^ \t\n\v\f\r"'\\,;&|` + "`" + `{}()\[\]<>@]+)`)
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

// What can start another command within a word of a shell's command line.
const (
	shellRuns = ";&|`("
	cmdRuns   = "&|"
)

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
	// read is false when the command goes past a limit, or when its credentials
	// cannot be told from the rest.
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
	program, arguments, _ := strings.Cut(command, " ")
	if arguments != redacted {
		return command == redacted
	}
	// "srv --token" can be a program and its option, and "bearer" a program.
	return !readCommand(program+" x", false).changed
}

// withoutCredentials returns a command with <redacted> for each credential in
// it. ok is false when it stays. It panics with errUnread.
//
// The API has a command as a text. The clients have its arguments too, and read
// those once before the text of them.
func withoutCredentials(text string, references bool) (line string, ok bool) {
	for range maxReadings {
		if len(text) > maxBytes {
			break
		}
		r := reader{references: references}
		next := r.line(words(text))
		if !r.held || next == text {
			return line, ok
		}
		line, text, ok = next, next, true
	}
	panic(errUnread{})
}

// words returns the arguments in a text, without the quotes around them.
func words(text string) []string {
	masked := maskReferences(text)
	var out []string
	// A quote that nothing closes is closed nowhere after it either.
	unclosed := map[string]bool{}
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
			out = append(out, text[start:start+len(opened[1])]+text[start+len(opened[0]):closed])
			end = closed + len(opened[2])
		} else {
			out = append(out, text[start:end])
		}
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

// argument is one still to be read.
type argument struct {
	word string
	// depth is how many command lines it is in.
	depth int
	// shell is what starts another command in it when it is for a shell.
	shell string
}

// reader reads a command's arguments once.
type reader struct {
	references bool
	// held is whether a credential was found, replaced or given by reference.
	held bool
}

// line returns the arguments, joined, with <redacted> for each credential.
func (r *reader) line(arguments []string) string {
	var out []string
	rest := make([]argument, 0, len(arguments))
	// Reversed, so that the words in an argument can be put in its place.
	push := func(words []string, depth int, shell string) {
		for i := len(words) - 1; i >= 0; i-- {
			rest = append(rest, argument{words[i], depth, shell})
		}
	}
	pop := func() argument {
		last := rest[len(rest)-1]
		rest = rest[:len(rest)-1]
		return last
	}
	push(arguments, 0, "")
	taken := takesNothing
	// What the option before says of this argument, and "/c" of all after it.
	lineFor, restFor := "", ""
	for len(rest) > 0 {
		one := pop()
		word, shell := one.word, firstNonEmpty(lineFor, one.shell, restFor)
		spaced := strings.ContainsAny(word, whitespace)
		if taken != takesNothing && isOption(word) {
			taken = takesNothing
		}
		before, value, what := "", "", takesNothing
		if taken != takesNothing && word == "" {
			value, what = redacted, taken
		} else if lineFor == "" || !spaced {
			before, value, what = findCredential(word, taken)
		}
		taken, lineFor = takesNothing, ""
		if what != takesNothing {
			// An argument with a space in it is whole. In a text without quotes
			// a header's value is the next word, or the next two.
			next := false
			if value == "" && !spaced && len(rest) > 0 && mayBeAValue(rest[len(rest)-1].word) {
				following := pop()
				before, value, next = before+" ", following.word, true
				shell = firstNonEmpty(shell, following.shell)
			}
			if !spaced && len(rest) > 0 && takesNext(value, what, rest[len(rest)-1].word) {
				token := pop()
				value += " " + token.word
				shell = firstNonEmpty(shell, token.shell)
			}
			if value != "" {
				value = r.shown(value, shell, keptRE)
			} else if next || spaced {
				value = redacted
			}
			out = append(out, r.withoutURLCredentials(before+value, shell))
			continue
		}
		if spaced {
			if inner := words(word); len(inner) != 1 || inner[0] != word {
				if one.depth == maxNesting {
					panic(errUnread{})
				}
				push(inner, one.depth+1, shell)
				continue
			}
		}
		if option := optionRE.FindStringSubmatch(word); option != nil {
			taken = takenBy(option[1], option[2])
		}
		if commandOptionRE.MatchString(word) {
			if lineFor = shellRuns; word[0] == '/' {
				lineFor, restFor = cmdRuns, cmdRuns
			}
		}
		out = append(out, r.withoutURLCredentials(word, shell))
	}
	text := r.withoutTokens(strings.Join(out, " "))
	r.held = r.held || strings.Contains(text, redacted)
	return text
}

func firstNonEmpty(texts ...string) string {
	for _, text := range texts {
		if text != "" {
			return text
		}
	}
	return ""
}

// shown returns what is written for a credential.
func (r *reader) shown(value, shell string, kept *regexp.Regexp) string {
	if value == "" {
		return value
	}
	r.held = true
	if outputRE.MatchString(value) || r.references && kept.MatchString(value) {
		return value
	}
	if strings.ContainsAny(value, shell) {
		// A part of it can be a command, and which one would not be seen.
		panic(errUnread{})
	}
	return redacted
}

// withoutTokens replaces what follows Bearer or Basic.
func (r *reader) withoutTokens(text string) string {
	masked := maskReferences(text)
	var out strings.Builder
	at := 0
	for _, match := range tokenRE.FindAllStringSubmatchIndex(masked, -1) {
		scheme, start, end := masked[match[2]:match[3]], match[4], match[5]
		token := text[start:end]
		if token == "$" && strings.HasPrefix(text[end:], "(") {
			r.held = true
			continue // what a command writes
		}
		if keptRE.MatchString(token) {
			r.held = true
			if r.references {
				continue
			}
		} else if !isTokenOf(scheme, masked[start:end]) {
			continue
		}
		out.WriteString(text[at:start] + redacted)
		at = end
	}
	return out.String() + text[at:]
}

// withoutURLCredentials replaces the user-info, the values of the query and the
// fragment of every URL.
func (r *reader) withoutURLCredentials(text, shell string) string {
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
		out.WriteString(text[at:start] + r.url(text[start:end], shell))
		at = end
	}
}

func isSchemeCharacter(c byte) bool {
	return c >= 'A' && c <= 'Z' || c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '+' || c == '.' || c == '-'
}

// url reads what follows the "://" of a URL. Every host that a parser can find in
// it stays.
func (r *reader) url(rest, shell string) string {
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
		out.WriteString(r.shown(rest[host:host+sign], shell, keptUserInfoRE) + "@")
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
		out.WriteString(rest[host:after] + r.shown(rest[after:authority], shell, keptUserInfoRE))
		out.WriteString(rest[authority:authority+1] + r.shown(rest[authority+1:sign], shell, keptUserInfoRE) + "@")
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
		if bare := equals < 0 && start > query; bare && shell != "" && given != "" && given != redacted {
			// A word alone is a command after the "&" of a shell.
			panic(errUnread{})
		}
		out.WriteString(rest[start:value] + r.shown(given, shell, keptRE))
		start = end
	}
	if fragment < len(rest) {
		out.WriteString("#" + r.shown(rest[fragment+1:], shell, keptRE))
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
// something about the argument when it is an option's value.
func findCredential(word string, taken takes) (before, value string, what takes) {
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
		if assigned == nil {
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

// takesNext reports whether a value is the word of a scheme alone, and the next
// argument its token.
func takesNext(value string, what takes, after string) bool {
	if !schemeRE.MatchString(value) || !mayBeAValue(after) {
		return false
	}
	return what == takesHeader || isTokenOf(value, after)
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
