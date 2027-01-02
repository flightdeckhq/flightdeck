// Package mcpidentity computes the identity of an MCP server for the MCP
// Protection Policy: the text two addresses must share to be the same
// server.
//
// It follows one written algorithm (ARCHITECTURE.md, MCP Protection Policy
// > Identity model) rather than net/url, because the URL parsers of Go,
// Python and Node read some URLs differently and a policy entry must mean
// one server everywhere. The other two implementations are
// sensor/flightdeck_sensor/interceptor/mcp_identity.py and
// plugin/hooks/scripts/mcp_identity.mjs; contracts/mcp_identity_vectors.json
// holds the cases all three pass.
//
// The package is outside api/internal so that other modules can use the
// same code as the API: the flightdeck binary, to evaluate a policy, and
// ingestion, to store a server's address that arrives over OpenTelemetry in
// its shown form.
package mcpidentity

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Kind says what a text is. It decides whether the text may be a URL: a
// program whose command reads like a URL must not borrow that URL's entry.
type Kind string

const (
	// KindURL is a text from a field that holds a server's URL.
	KindURL Kind = "url"
	// KindCommand is the command line of a stdio server.
	KindCommand Kind = "command"
	// KindEntry is a policy entry, or a text whose caller does not know
	// which of the two it is.
	KindEntry Kind = "entry"
)

// LookupEnv reads one environment variable, as os.LookupEnv does. A nil
// LookupEnv is an environment with nothing set.
type LookupEnv func(name string) (string, bool)

// Errors StoredForm returns. Their texts reach the operator.
var (
	ErrUnreadableURL = errors.New("server_url cannot be read for certain; write it as https://host/path, " +
		"with an IPv6 address in brackets and an international host in its xn-- form")
	ErrNamedAddress = errors.New("a named:// address is named://<authority>/<name>, " +
		"the authority one of claude-code, claude.ai, litellm, openai, unidentified")
	ErrUnreadableCommand = errors.New("the command in server_url cannot be read for certain: an argument with a " +
		"space in it, such as a line for a shell, holds a credential, or one goes on in the next argument, or the " +
		"command has more than " + strconv.Itoa(maxBytes) + " bytes or <redacted> for all its arguments; write " +
		"${NAME} for the credential, or give it in the server's environment")
)

const (
	namedPrefix = "named://"
	stdioPrefix = "stdio://"
	// unreadablePrefix starts the shown form of a URL that cannot be read.
	unreadablePrefix = namedPrefix + "unreadable/"
	// unnamedServer stands for the name of a server that reports none.
	unnamedServer = "unnamed"

	// whitespace is all the algorithm calls whitespace. strings.TrimSpace
	// and \s also take characters the other languages' versions do not.
	whitespace = " \t\n\v\f\r"

	// maskByte replaces a reference where a text is searched for the
	// characters that delimit a URL's parts. A URL holding a real NUL is
	// refused before the mask is read.
	maskByte = "\x00"

	maxPort = 65535
	// maxPortDigits is the length of maxPort: a longer number, leading
	// zeros aside, is out of range whatever it is.
	maxPortDigits = 5
	ipv6Groups    = 8
)

var (
	// A reference to an environment variable: ${NAME} or ${NAME:-default}.
	refRE = regexp.MustCompile(`\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}`)
	// What a command expands: a reference, or a bare $NAME.
	commandVarRE = regexp.MustCompile(`\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)`)

	whitespaceRunRE = regexp.MustCompile(`[ \t\n\v\f\r]+`)

	// The classes are written out: (?i) also folds U+017F into "s".
	urlSchemeRE = regexp.MustCompile(`^(?:[hH][tT][tT][pP][sS]?|[wW][sS][sS]?):`)
	urlRE       = regexp.MustCompile(`^([hH][tT][tT][pP][sS]?|[wW][sS][sS]?)://([^/\\?#]+)([^?#]*)`)
	hostPortRE  = regexp.MustCompile(`^(\[[^\]]*\]|[^:]*)(?::([0-9]*))?$`)
	hostRE      = regexp.MustCompile(`^[a-z0-9_-]+(?:\.[a-z0-9_-]+)*$`)
	numberRE    = regexp.MustCompile(`^(?:[0-9]+|0x[0-9a-f]*)$`)
	octetRE     = regexp.MustCompile(`^(?:0|[1-9][0-9]{0,2})$`)
	ipv6CharsRE = regexp.MustCompile(`^[0-9a-f:.]+$`)
	ipv6GroupRE = regexp.MustCompile(`^[0-9a-f]{1,4}$`)

	// The start of a masked URL that holds references: what may be a
	// scheme, its colon and the slashes after it.
	maskedStartRE  = regexp.MustCompile(`^([A-Za-z\x00]*)(:?)(/*)`)
	maskedSchemeRE = regexp.MustCompile(`^[A-Za-z\x00]*://`)

	// A host in Unicode, with a port or without.
	unicodeHostRE = regexp.MustCompile(`^([^:]*[^\x00-\x7f][^:]*)(:[0-9]+)?$`)
	// An address with a port, without brackets.
	bareIPv6PortRE = regexp.MustCompile(`^(.*):([0-9]+)$`)
)

var defaultPorts = map[string]string{"http": "80", "ws": "80", "https": "443", "wss": "443"}

// namedAuthorities are the platforms that name servers. The authority says
// who gave the name, so an entry with another one would match nothing.
var namedAuthorities = map[string]bool{
	"claude-code": true, "claude.ai": true, "litellm": true, "openai": true, "unidentified": true,
}

// MatchForm returns the form two servers are compared in, with references
// expanded from env. ok is false for a URL that cannot be read for certain,
// or whose shown form would name another server: it is no server's address
// and matches no entry.
//
// The result can hold the value of a secret variable. It must not be sent,
// logged or stored; ShownForm is for that.
func MatchForm(text string, kind Kind, env LookupEnv) (form string, ok bool) {
	text = trim(text)
	if kind == KindEntry {
		if hasPrefixFold(text, namedPrefix) {
			return canonicalNamed(text), true
		}
		text, _ = entryAddress(text)
	}
	if kind != KindCommand {
		expanded := trim(expand(refRE, text, env))
		if kind == KindURL || urlSchemeRE.MatchString(expanded) {
			form, ok = canonicalURL(expanded)
			if !ok || shownAsAnother(text, form, env) {
				return "", false
			}
			return form, true
		}
	}
	form = canonicalCommand(expand(commandVarRE, text, env))
	if kind == KindEntry && IsForAnyCredential(form) {
		form, _ = ReplacedForm(form)
	}
	return form, true
}

// ReplacedForm returns the match form of a command, of which text is the match
// or the shown form, with <redacted> for each credential in it, also for one
// that is given by reference. ok is false for a command without a credential
// or that cannot be read, and for an address that is no command.
func ReplacedForm(text string) (form string, ok bool) {
	if !hasPrefixFold(text, stdioPrefix) {
		return "", false
	}
	r := readCommand(dropStdioPrefix(text), false)
	if !r.read {
		return canonicalCommand(text), false
	}
	line := text
	if r.changed {
		line = r.line
	}
	return canonicalCommand(line), strings.Contains(line, redacted)
}

// IsForAnyCredential reports whether a policy entry is for a command in its
// replaced form, whatever credential the command is started with. One that
// version 0.12.2 or earlier stored has the credential it was typed with.
func IsForAnyCredential(storedForm string) bool {
	return strings.Contains(storedForm, redacted)
}

// HasQuotedCredential reports whether a policy entry is for a command with a
// credential and has quotes around an argument. Version 0.12.2 and earlier stored
// them as they were typed. A client knows a command's arguments without quotes, so
// such an entry applies to no server, though its shown form is a server's.
func HasQuotedCredential(storedForm string) bool {
	text := dropStdioPrefix(trim(storedForm))
	if readsAsURL(text) || couldBeURL(text) {
		return false
	}
	r := readCommand(text, true)
	return r.read && r.changed && collapse(strings.Join(words(text), " ")) != collapse(text)
}

// ShownForm returns the form that may leave the process. It is computed
// without an environment: a reference stays ${NAME}, its default left out.
// A URL that cannot be read becomes named://unreadable/<serverName>, since
// its text may hold a password. In a command <redacted> stands for each
// credential, and for all arguments of one that cannot be read.
func ShownForm(text string, kind Kind, serverName string) string {
	text = trim(text)
	if kind == KindEntry {
		if hasPrefixFold(text, namedPrefix) {
			return canonicalNamed(text)
		}
		address, ok := entryAddress(text)
		if !ok {
			return unreadableForm(serverName)
		}
		text = address
	}
	if kind == KindURL || (kind == KindEntry && readsAsURL(text)) {
		form, ok := urlKeepingReferences(text)
		if !ok {
			return unreadableForm(serverName)
		}
		return hideDefaults(form)
	}
	command := dropStdioPrefix(hideDefaults(text))
	if r := readCommand(command, true); r.changed {
		command = r.line
	}
	return canonicalCommand(command)
}

// StoredForm returns the text the API keeps for a policy entry: references
// stay as typed, because the environment that counts is the agent's. In a
// command <redacted> stands for each credential.
func StoredForm(text string) (string, error) {
	text = trim(text)
	if hasPrefixFold(text, namedPrefix) {
		named := canonicalNamed(text)
		authority, name, _ := strings.Cut(named[len(namedPrefix):], "/")
		if !namedAuthorities[authority] || name == "" {
			return "", ErrNamedAddress
		}
		return named, nil
	}
	address := dropStdioPrefix(text)
	if readsAsURL(address) || couldBeURL(address) {
		form, ok := urlKeepingReferences(address)
		if !ok {
			return "", ErrUnreadableURL
		}
		return form, nil
	}
	r, line := readCommand(address, true), address
	if r.changed {
		line = r.line
	}
	if !r.read || hidesArguments(collapse(line)) {
		return "", ErrUnreadableCommand
	}
	if !refRE.MatchString(line) {
		return canonicalCommand(line), nil
	}
	if r.changed {
		return collapse(line), nil
	}
	return text, nil
}

// EntryTexts returns the texts a stored policy entry is read as, one for each
// server it can name. That is the entry itself, unless version 0.11 or
// earlier stored it with a host that no URL has: an IPv6 address without its
// brackets, whose last group may be a port, or an international name in
// Unicode. Only an entry is read this way, never a server's address.
func EntryTexts(stored string) []string {
	text := dropStdioPrefix(trim(stored))
	parts := urlRE.FindStringSubmatch(text)
	if parts == nil || refRE.MatchString(parts[2]) {
		return []string{stored}
	}
	before, after := parts[1]+"://", text[len(parts[1])+len("://")+len(parts[2]):]
	var texts []string
	for _, hostPort := range olderHosts(parts[2][strings.LastIndex(parts[2], "@")+1:]) {
		texts = append(texts, before+hostPort+after)
	}
	if texts == nil {
		return []string{stored}
	}
	return texts
}

// IsUnreadable reports whether a shown form stands for a URL that cannot be
// read.
func IsUnreadable(shownForm string) bool {
	return strings.HasPrefix(shownForm, unreadablePrefix)
}

// IsUnreadableCommand reports whether a shown form stands for a command that
// cannot be read: it has the program alone, and names no server.
func IsUnreadableCommand(shownForm string) bool {
	return hasPrefixFold(shownForm, stdioPrefix) && hidesArguments(dropStdioPrefix(shownForm))
}

// EntryMayBeURL reports whether a policy entry is a URL, or could be one on
// a host where its first reference holds one, or the rest of its scheme.
func EntryMayBeURL(text string) bool {
	text = trim(text)
	if hasPrefixFold(text, namedPrefix) {
		return false
	}
	text = dropStdioPrefix(text)
	if readsAsURL(text) {
		return true
	}
	first := refRE.FindStringSubmatchIndex(text)
	const defaultStart = 4 // the index pair of the ":-default" group
	if first == nil || first[defaultStart] >= 0 {
		return false
	}
	return startsAScheme(text[:first[0]])
}

// Fingerprint is the full 64-character hex SHA-256 of
// `address + 0x00 + name`. The 0x00 separator prevents
// collisions between (https://a.com, bservice) and
// (https://a.combservice, "") — without a non-printable separator a
// plain concatenation hash collides on those.
func Fingerprint(address, name string) string {
	sum := sha256.Sum256([]byte(address + "\x00" + name))
	return hex.EncodeToString(sum[:])
}

// FingerprintShort is the first 16 hex characters of Fingerprint —
// the display fingerprint surfaced in the dashboard and in policy
// entries.
func FingerprintShort(address, name string) string {
	return Fingerprint(address, name)[:16]
}

// ----- text -----------------------------------------------------

func trim(s string) string { return strings.Trim(s, whitespace) }

func collapse(s string) string { return trim(whitespaceRunRE.ReplaceAllString(s, " ")) }

// lower lowercases A to Z and nothing else.
func lower(s string) string {
	b := []byte(s)
	for i, c := range b {
		if c >= 'A' && c <= 'Z' {
			b[i] = c + ('a' - 'A')
		}
	}
	return string(b)
}

func hasPrefixFold(s, prefix string) bool {
	return len(s) >= len(prefix) && lower(s[:len(prefix)]) == prefix
}

// dropStdioPrefix drops every leading stdio://, so that reading a form
// again gives the same form.
func dropStdioPrefix(s string) string {
	for hasPrefixFold(s, stdioPrefix) {
		s = trim(s[len(stdioPrefix):])
	}
	return s
}

// expand replaces what re finds with its value in env, else with its
// default, else leaves it. A value is not expanded again.
func expand(re *regexp.Regexp, text string, env LookupEnv) string {
	return re.ReplaceAllStringFunc(text, func(match string) string {
		groups := re.FindStringSubmatch(match)
		name := groups[1]
		if name == "" {
			name = groups[4] // a bare $NAME
		}
		if env != nil {
			if value, ok := env(name); ok {
				return value
			}
		}
		if groups[2] != "" {
			return groups[3]
		}
		return match
	})
}

// hideDefaults writes every reference as ${NAME}.
func hideDefaults(text string) string { return refRE.ReplaceAllString(text, "$${$1}") }

// entryAddress returns an entry's text without its stdio:// prefixes. One
// that could be a URL loses what it would lose as one: a query, a fragment
// and a user-info can hold a password. ok is false when the user-info cannot
// be told from the rest.
func entryAddress(text string) (address string, ok bool) {
	text = dropStdioPrefix(text)
	if readsAsURL(text) || !couldBeURL(text) {
		return text, true
	}
	form, ok := urlKeepingReferences(text)
	if !ok {
		return text, false
	}
	return form, true
}

// ----- addresses that are not URLs --------------------------------

func canonicalNamed(text string) string {
	authority, name, _ := strings.Cut(text[len(namedPrefix):], "/")
	return namedPrefix + lower(authority) + "/" + collapse(name)
}

func canonicalCommand(text string) string {
	return stdioPrefix + collapse(dropStdioPrefix(trim(text)))
}

func unreadableForm(serverName string) string {
	name := collapse(serverName)
	if name == "" {
		name = unnamedServer
	}
	return unreadablePrefix + name
}

// ----- URLs -------------------------------------------------------

// readsAsURL reports whether an entry's text is a URL as far as the text
// alone says, its references standing for their defaults.
func readsAsURL(text string) bool {
	return urlSchemeRE.MatchString(trim(expand(refRE, text, nil)))
}

// couldBeURL reports whether an entry's text is a URL where its first
// reference holds one, or the rest of its scheme, whatever its default is.
// A text with a space or a backslash is a command, unless "://" follows the
// scheme: a path of Windows starts with a reference too.
func couldBeURL(text string) bool {
	first := refRE.FindStringIndex(text)
	if first == nil || !startsAScheme(text[:first[0]]) {
		return false
	}
	masked := maskReferences(text)
	return maskedSchemeRE.MatchString(masked) || !strings.ContainsAny(masked, whitespace+`\`)
}

func startsAScheme(text string) bool {
	text = lower(text)
	for scheme := range defaultPorts {
		if strings.HasPrefix(scheme, text) {
			return true
		}
	}
	return false
}

// maskReferences has the length of text, so that a position in one is a
// position in the other.
func maskReferences(text string) string {
	return refRE.ReplaceAllStringFunc(text, func(ref string) string {
		return strings.Repeat(maskByte, len(ref))
	})
}

// shownAsAnother reports whether the shown form of a URL that is read as
// form names another server, once the references left in it are expanded too.
// A value in the user-info can end the authority:
// https://evil.example${SHELL}@h.example/${TENANT} connects to evil.example.
func shownAsAnother(text, form string, env LookupEnv) bool {
	if !refRE.MatchString(text) {
		return false
	}
	shown, ok := urlKeepingReferences(text)
	if !ok {
		return true
	}
	named, ok := canonicalURL(trim(expand(refRE, shown, env)))
	return !ok || named != form
}

// urlKeepingReferences drops the query, the fragment and the user-info of a
// URL whose references are not expanded, and canonicalises what does not
// depend on them. ok is false when no value of the references makes the URL
// readable.
func urlKeepingReferences(text string) (form string, ok bool) {
	if !refRE.MatchString(text) {
		return canonicalURL(text)
	}
	masked := maskReferences(text)
	if end := strings.IndexAny(masked, "?#"); end >= 0 {
		text, masked = text[:end], masked[:end]
	}
	// A space the query followed is part of the path; a form must not end
	// in one, or reading it again would trim it.
	if kept := strings.TrimRight(masked, " "); kept != masked {
		escaped := strings.Repeat("%20", len(masked)-len(kept))
		text, masked = text[:len(kept)]+escaped, kept+escaped
	}
	if hasControlOrBackslash(refRE.ReplaceAllString(text, "")) {
		return "", false
	}

	start := maskedStartRE.FindStringSubmatch(masked)
	scheme, colon, slashes := start[1], start[2] != "", len(start[3])
	authorityStart := 0
	switch {
	case colon && slashes == len("//"):
		authorityStart = len(start[0])
	case !strings.Contains(scheme, maskByte), colon && slashes > 0:
		return "", false
	}
	authorityEnd := len(text)
	if slash := strings.Index(masked[authorityStart:], "/"); slash >= 0 {
		authorityEnd = authorityStart + slash
	}
	userInfo := strings.LastIndex(masked[authorityStart:authorityEnd], "@") + 1
	if authorityStart > 0 && authorityStart+userInfo == authorityEnd {
		return "", false
	}
	if authorityStart == 0 && userInfo > 0 {
		// The reference it starts with may hold the scheme as well as the
		// user-info, so the user-info cannot be cut off for certain.
		return "", false
	}
	before := text[:authorityStart]
	authority := text[authorityStart+userInfo : authorityEnd]
	path := text[authorityEnd:]

	if authorityStart == 0 || refRE.MatchString(before) {
		return before + authority + path, true
	}
	if !urlSchemeRE.MatchString(before) {
		return "", false
	}
	if refRE.MatchString(authority) {
		return lower(before) + authority + path, true
	}
	if !refRE.MatchString(path) {
		return canonicalURL(before + authority + path)
	}
	origin, ok := canonicalURL(before + authority)
	return origin + path, ok
}

func hasControlOrBackslash(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < ' ' || s[i] == 0x7f || s[i] == '\\' {
			return true
		}
	}
	return false
}

// canonicalURL reads a URL without references strictly. ok is false for
// anything that common parsers may read differently.
func canonicalURL(text string) (form string, ok bool) {
	head := text
	if end := strings.IndexAny(text, "?#"); end >= 0 {
		head = text[:end]
	}
	if hasControlOrBackslash(head) {
		return "", false
	}
	parts := urlRE.FindStringSubmatch(text)
	if parts == nil {
		return "", false
	}
	scheme, authority, path := lower(parts[1]), parts[2], parts[3]
	hostPort := hostPortRE.FindStringSubmatch(authority[strings.LastIndex(authority, "@")+1:])
	if hostPort == nil {
		return "", false
	}
	host, ok := canonicalHost(hostPort[1])
	if !ok {
		return "", false
	}
	port, ok := canonicalPort(hostPort[2], scheme)
	if !ok {
		return "", false
	}
	return scheme + "://" + host + port + canonicalPath(path), true
}

// canonicalPort returns ":<port>", or nothing for the scheme's default.
func canonicalPort(digits, scheme string) (port string, ok bool) {
	if digits == "" {
		return "", true
	}
	digits = strings.TrimLeft(digits, "0")
	if digits == "" {
		digits = "0"
	}
	if len(digits) > maxPortDigits {
		return "", false
	}
	if n, err := strconv.Atoi(digits); err != nil || n > maxPort {
		return "", false
	}
	if digits == defaultPorts[scheme] {
		return "", true
	}
	return ":" + digits, true
}

func canonicalHost(host string) (string, bool) {
	host = lower(host)
	if strings.HasPrefix(host, "[") && strings.HasSuffix(host, "]") {
		return canonicalIPv6(host[1 : len(host)-1])
	}
	host = strings.TrimSuffix(host, ".")
	if !hostRE.MatchString(host) {
		return "", false
	}
	labels := strings.Split(host, ".")
	if numberRE.MatchString(labels[len(labels)-1]) {
		// Browsers' parsers read 127.1 and 0x7f000001 as 127.0.0.1, others
		// as a name.
		if _, ok := ipv4Octets(labels); !ok {
			return "", false
		}
	}
	return host, true
}

func ipv4Octets(labels []string) (octets [4]int, ok bool) {
	if len(labels) != len(octets) {
		return octets, false
	}
	for i, label := range labels {
		n, err := strconv.Atoi(label)
		if !octetRE.MatchString(label) || err != nil || n > 255 {
			return octets, false
		}
		octets[i] = n
	}
	return octets, true
}

// canonicalIPv6 writes an address in its short form: no leading zeros, the
// first longest run of two or more zero groups as "::".
func canonicalIPv6(address string) (string, bool) {
	if !ipv6CharsRE.MatchString(address) {
		return "", false
	}
	if strings.Contains(address, ".") {
		colon := strings.LastIndex(address, ":")
		if colon <= 0 {
			return "", false
		}
		o, ok := ipv4Octets(strings.Split(address[colon+1:], "."))
		if !ok {
			return "", false
		}
		address = fmt.Sprintf("%s:%x:%x", address[:colon], o[0]<<8|o[1], o[2]<<8|o[3])
	}
	if strings.Count(address, "::") > 1 || strings.Contains(address, ":::") {
		return "", false
	}
	var groups []string
	if before, after, short := strings.Cut(address, "::"); short {
		head, tail := splitGroups(before), splitGroups(after)
		if len(head)+len(tail) >= ipv6Groups {
			return "", false
		}
		groups = head
		for len(groups) < ipv6Groups-len(tail) {
			groups = append(groups, "0")
		}
		groups = append(groups, tail...)
	} else {
		groups = strings.Split(address, ":")
	}
	if len(groups) != ipv6Groups {
		return "", false
	}
	for i, group := range groups {
		if !ipv6GroupRE.MatchString(group) {
			return "", false
		}
		if groups[i] = strings.TrimLeft(group, "0"); groups[i] == "" {
			groups[i] = "0"
		}
	}
	runStart, runLen := -1, 1
	for i := 0; i < ipv6Groups; {
		end := i
		for end < ipv6Groups && groups[end] == "0" {
			end++
		}
		if end-i > runLen {
			runStart, runLen = i, end-i
		}
		i = max(end, i+1)
	}
	if runStart < 0 {
		return "[" + strings.Join(groups, ":") + "]", true
	}
	return "[" + strings.Join(groups[:runStart], ":") + "::" + strings.Join(groups[runStart+runLen:], ":") + "]", true
}

func splitGroups(s string) []string {
	if s == "" {
		return nil
	}
	return strings.Split(s, ":")
}

// olderHosts returns the hosts, each with its port, that one written as
// version 0.11 and earlier stored it stands for; none for any other.
func olderHosts(hostPort string) []string {
	if parts := unicodeHostRE.FindStringSubmatch(hostPort); parts != nil {
		return []string{asciiHost(parts[1]) + parts[2]}
	}
	var hosts []string
	if parts := bareIPv6PortRE.FindStringSubmatch(hostPort); parts != nil {
		if _, ok := canonicalIPv6(lower(parts[1])); ok {
			hosts = append(hosts, "["+parts[1]+"]:"+parts[2])
		}
	}
	if _, ok := canonicalIPv6(lower(hostPort)); ok {
		hosts = append(hosts, "["+hostPort+"]")
	}
	return hosts
}

// asciiHost writes a host's Unicode labels in their xn-- form, as they are:
// characters are not mapped to others.
func asciiHost(host string) string {
	labels := strings.Split(host, ".")
	for i, label := range labels {
		if strings.IndexFunc(label, func(r rune) bool { return r >= utf8.RuneSelf }) >= 0 {
			labels[i] = "xn--" + punycode([]rune(label))
		}
	}
	return strings.Join(labels, ".")
}

// punycode encodes a label (RFC 3492, section 6.3; the constants are its
// section 5).
func punycode(label []rune) string {
	const base, tMin, tMax, skew, damp, initialBias = 36, 1, 26, 38, 700, 72
	const digits = "abcdefghijklmnopqrstuvwxyz0123456789"
	var out strings.Builder
	for _, r := range label {
		if r < utf8.RuneSelf {
			out.WriteRune(r)
		}
	}
	basic := out.Len()
	if basic > 0 {
		out.WriteByte('-')
	}
	next, delta, bias := rune(utf8.RuneSelf), 0, initialBias
	for handled := basic; handled < len(label); next++ {
		least := rune(utf8.MaxRune)
		for _, r := range label {
			if r >= next {
				least = min(least, r)
			}
		}
		delta += int(least-next) * (handled + 1)
		next = least
		for _, r := range label {
			if r < next {
				delta++
			}
			if r != next {
				continue
			}
			rest := delta
			for k := base; ; k += base {
				threshold := min(max(k-bias, tMin), tMax)
				if rest < threshold {
					break
				}
				out.WriteByte(digits[threshold+(rest-threshold)%(base-threshold)])
				rest = (rest - threshold) / (base - threshold)
			}
			out.WriteByte(digits[rest])
			if handled == basic {
				delta /= damp
			} else {
				delta /= 2
			}
			handled++
			delta += delta / handled
			for bias = 0; delta > (base-tMin)*tMax/2; bias += base {
				delta /= base - tMin
			}
			bias += (base - tMin + 1) * delta / (delta + skew)
			delta = 0
		}
		delta++
	}
	return out.String()
}

// canonicalPath decodes the escapes that change nothing, escapes the bytes
// a path may not hold and resolves dot segments. A '%' that starts no escape
// is one of those bytes: kept, it could form a new escape with what follows.
func canonicalPath(path string) string {
	path = strings.ToValidUTF8(path, "\uFFFD")
	var out strings.Builder
	for i := 0; i < len(path); i++ {
		c := path[i]
		if c == '%' {
			if decoded, ok := decodeEscape(path[i+1:]); ok {
				if isUnreserved(decoded) {
					out.WriteByte(decoded)
				} else {
					fmt.Fprintf(&out, "%%%02X", decoded)
				}
				i += 2
				continue
			}
		}
		if isUnreserved(c) || strings.IndexByte("!$&'()*+,;=:@/", c) >= 0 {
			out.WriteByte(c)
		} else {
			fmt.Fprintf(&out, "%%%02X", c)
		}
	}
	if out.Len() == 0 {
		return ""
	}
	segments := strings.Split(out.String(), "/")[1:]
	kept := make([]string, 0, len(segments))
	for i, segment := range segments {
		last := i == len(segments)-1
		switch segment {
		case "..":
			if len(kept) > 0 {
				kept = kept[:len(kept)-1]
			}
		case ".":
		default:
			kept = append(kept, segment)
			continue
		}
		if last {
			kept = append(kept, "")
		}
	}
	if resolved := "/" + strings.Join(kept, "/"); resolved != "/" {
		return resolved
	}
	return ""
}

func decodeEscape(s string) (decoded byte, ok bool) {
	if len(s) < 2 {
		return 0, false
	}
	b, err := hex.DecodeString(s[:2])
	if err != nil {
		return 0, false
	}
	return b[0], true
}

func isUnreserved(c byte) bool {
	return c >= 'A' && c <= 'Z' || c >= 'a' && c <= 'z' || c >= '0' && c <= '9' ||
		strings.IndexByte("-._~", c) >= 0
}
