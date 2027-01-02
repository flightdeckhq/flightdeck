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
// withoutCredentials writes <redacted> in the place of each, for the shown and
// the stored form of a command.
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

	longOptionRE  = regexp.MustCompile(`^--[A-Za-z]`)
	shortOptionRE = regexp.MustCompile(`^-[!-~]?$`)
	optionRE      = regexp.MustCompile(`^(--?)([A-Za-z_][A-Za-z0-9_.-]*)$`)
	assignmentRE  = regexp.MustCompile(`^((?:--?)?)([A-Za-z_][A-Za-z0-9_.-]*)=`)
	// The argument after one of these is a command line.
	commandOptionRE = regexp.MustCompile(`^(?:-[A-Za-z]*c|/[cCkK])$`)

	headerRE = regexp.MustCompile("^[!#$%&'*+.^_`|~0-9A-Za-z-]+:[ \\t\\n\\v\\f\\r]*")
	portRE   = regexp.MustCompile(`^[0-9]{1,5}$`)
	base64RE = regexp.MustCompile(`^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$`)
	schemeRE = regexp.MustCompile(`^(?:` + schemeWord + `)$`)
	// Values that are no values but references.
	keptRE         = regexp.MustCompile(`^(?:(?:` + schemeWord + `)[ \t\n\v\f\r]+)?(?:` + bareRef + `)+$`)
	keptUserInfoRE = regexp.MustCompile(`^(?:` + bareRef + `|:)+$`)

	// A scheme and its token wherever they stand in a masked text.
	tokenRE = regexp.MustCompile(`(?:^|[^A-Za-z0-9_-])(` + bearerWord + `|` + basicWord + `)[ \t\n\v\f\r]+\\?["']?` +
		`([^ \t\n\v\f\r"'\\,;{}()\[\]<>]+)`)
	urlStartRE = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9+.-]*://`)
	portEndRE  = regexp.MustCompile(`^:[0-9\x00]*$`)
)

// nameEnd is the end of a name that says nothing of it: API_KEY_2.
const nameEnd = "0123456789-_."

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

// withoutCredentials returns a command with <redacted> for each credential in
// it, its arguments joined by spaces and without quotes. ok is false when that
// is the text already, or when it holds no credential. With references a
// credential that is given as ${NAME} stays, as it is no value.
//
// The result read again gives itself, so a text copied from an event names the
// server the event is about.
func withoutCredentials(command string, references bool) (line string, ok bool) {
	for {
		next, again := rewritten(command, words(command), references)
		if !again {
			return line, ok
		}
		line, command, ok = next, next, true
	}
}

// rewritten returns text, whose arguments are given, as one reading writes it.
// ok is false when it stays or they hold no credential.
func rewritten(text string, arguments []string, references bool) (line string, ok bool) {
	line = replaceCredentials(arguments, references)
	held := strings.Contains(line, redacted) ||
		references && strings.Contains(replaceCredentials(arguments, false), redacted)
	return line, held && line != text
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

// replaceCredentials reads a command's arguments once.
func replaceCredentials(arguments []string, references bool) string {
	var out []string
	rest := make([]string, 0, len(arguments))
	// Reversed, so that the words in an argument can be put in its place.
	push := func(arguments []string) {
		for i := len(arguments) - 1; i >= 0; i-- {
			rest = append(rest, arguments[i])
		}
	}
	pop := func() string {
		last := rest[len(rest)-1]
		rest = rest[:len(rest)-1]
		return last
	}
	push(arguments)
	taken, lineFollows := takesNothing, false
	for len(rest) > 0 {
		word := pop()
		spaced := strings.ContainsAny(word, whitespace)
		if isOption(word) {
			taken = takesNothing
		}
		before, value, what := "", "", takesNothing
		if !lineFollows || !spaced {
			before, value, what = findCredential(word, taken)
		}
		taken, lineFollows = takesNothing, false
		if what != takesNothing {
			if value == "" && len(rest) > 0 && !isOption(rest[len(rest)-1]) {
				value = pop()
				before += " "
			}
			if len(rest) > 0 && takesNext(value, what, rest[len(rest)-1]) {
				value += " " + pop()
			}
			if value != "" && (!references || !keptRE.MatchString(value)) {
				value = redacted
			}
			out = append(out, before+value)
			continue
		}
		if spaced {
			if inner := words(word); len(inner) != 1 || inner[0] != word {
				push(inner)
				continue
			}
		}
		if option := optionRE.FindStringSubmatch(word); option != nil {
			taken = takenBy(option[1], option[2])
		}
		lineFollows = commandOptionRE.MatchString(word)
		out = append(out, word)
	}
	return withoutTokens(withoutURLCredentials(strings.Join(out, " "), references), references)
}

// isOption reports whether an argument is an option, and so not the value of
// the one before it. A key can start with a "-", so what follows a single one
// is an option when it is one character, or when it takes a credential itself.
func isOption(word string) bool {
	if longOptionRE.MatchString(word) || word == "--" || shortOptionRE.MatchString(word) {
		return true
	}
	option := assignmentRE.FindStringSubmatch(word)
	if option == nil {
		option = optionRE.FindStringSubmatch(word)
	}
	return option != nil && option[1] == "-" && takenBy("-", option[2]) != takesNothing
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
	switch taken {
	case takesCredential:
		if word != "" && !urlStartRE.MatchString(word) {
			return "", word, takesCredential
		}
	case takesHeader, takesHostOrHeader:
		if header := headerRE.FindString(word); header != "" {
			value := word[len(header):]
			port := taken == takesHostOrHeader && portRE.MatchString(value)
			if !port && !strings.HasPrefix(value, "//") {
				return header, value, takesHeader
			}
		}
	}
	if assigned := assignmentRE.FindStringSubmatch(word); assigned != nil {
		before, value, what = findCredential(word[len(assigned[0]):], takenBy(assigned[1], assigned[2]))
		if what != takesNothing {
			return assigned[0] + before, value, what
		}
	}
	return "", "", takesNothing
}

// takesNext reports whether a value is the word of a scheme alone, and the next
// argument its token.
func takesNext(value string, what takes, after string) bool {
	if !schemeRE.MatchString(value) || isOption(after) {
		return false
	}
	return what == takesHeader || isTokenOf(value, after)
}

// isTokenOf reports whether token is what follows scheme outside a header. The
// word "basic" means other things too.
func isTokenOf(scheme, token string) bool {
	switch lower(scheme) {
	case "bearer":
		return !strings.HasPrefix(token, "-") && !urlStartRE.MatchString(token)
	case "basic":
		if !base64RE.MatchString(token) {
			return false
		}
		decoded, err := base64.StdEncoding.DecodeString(token)
		return err == nil && bytes.IndexByte(decoded, ':') >= 0
	}
	return false
}

// withoutTokens replaces what follows Bearer or Basic.
func withoutTokens(text string, references bool) string {
	masked := maskReferences(text)
	var out strings.Builder
	at := 0
	for _, match := range tokenRE.FindAllStringSubmatchIndex(masked, -1) {
		scheme, start, end := masked[match[2]:match[3]], match[4], match[5]
		if keptRE.MatchString(text[start:end]) {
			if references {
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
func withoutURLCredentials(text string, references bool) string {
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
		end := len(masked)
		if space := strings.IndexAny(masked[start:], whitespace); space >= 0 {
			end = start + space
		}
		if scheme > 0 && (masked[scheme-1] == '\'' || masked[scheme-1] == '"') {
			if closed := strings.IndexByte(masked[start:end], masked[scheme-1]); closed >= 0 {
				end = start + closed
			}
		}
		out.WriteString(text[at:start] + urlWithoutCredentials(text[start:end], references))
		at = end
	}
}

func isSchemeCharacter(c byte) bool {
	return c >= 'A' && c <= 'Z' || c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '+' || c == '.' || c == '-'
}

// urlWithoutCredentials reads what follows the "://" of a URL.
func urlWithoutCredentials(rest string, references bool) string {
	masked := maskReferences(rest)
	path := firstOf(masked, "/?#", 0)
	host := strings.LastIndexByte(masked[:path], '@') + 1
	if host == 0 && !mayEndInAPort(masked[:path]) {
		// A password that holds one of these, which ought to be escaped there.
		host = strings.LastIndexByte(masked, '@') + 1
		path = firstOf(masked, "/?#", host)
	}
	query := firstOf(masked, "?#", path)
	fragment := firstOf(masked, "#", query)

	shown := func(value string, kept *regexp.Regexp) string {
		if value == "" || references && kept.MatchString(value) {
			return value
		}
		return redacted
	}
	var out strings.Builder
	if host > 0 {
		out.WriteString(shown(rest[:host-1], keptUserInfoRE) + "@")
	}
	out.WriteString(rest[host:query])
	for start := query; start < fragment; {
		// After the "?" or a "&".
		end := firstOf(masked[:fragment], "&", start+1)
		value := start + 1
		if equals := strings.IndexByte(masked[value:end], '='); equals >= 0 {
			value += equals + 1
		}
		out.WriteString(rest[start:value] + shown(rest[value:end], keptRE))
		start = end
	}
	if fragment < len(rest) {
		out.WriteString("#" + shown(rest[fragment+1:], keptRE))
	}
	return out.String()
}

// mayEndInAPort reports whether what follows the last colon of a masked
// authority can be a port, or there is no colon. An IPv6 address ends in a
// bracket.
func mayEndInAPort(authority string) bool {
	colon := strings.LastIndexByte(authority, ':')
	return colon < 0 || strings.HasSuffix(authority, "]") || portEndRE.MatchString(authority[colon:])
}

// firstOf returns the position of the first of characters from start on, else
// the text's end.
func firstOf(text, characters string, start int) int {
	if at := strings.IndexAny(text[start:], characters); at >= 0 {
		return start + at
	}
	return len(text)
}
