package mcpidentity

import (
	"encoding/json"
	"errors"
	"math/rand/v2"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

type commandVector struct {
	ID    string   `json:"id"`
	Text  string   `json:"text"`
	Args  []string `json:"args"`
	Shown *string  `json:"shown"`
	// Replaced is a text, absent when it is as Shown, or false when the command
	// cannot be read then.
	Replaced any `json:"replaced"`
	// Times says what a character in the texts stands for: a text and how
	// often it is repeated.
	Times map[string][2]any `json:"times"`
}

// commandPair is two commands, each a text or a client's arguments.
type commandPair struct {
	ID       string
	Commands [2]any
}

func (p commandPair) read(n int, references bool) reading {
	if text, ok := p.Commands[n].(string); ok {
		return readCommand(text, references)
	}
	var arguments []string
	for _, argument := range p.Commands[n].([]any) {
		arguments = append(arguments, argument.(string))
	}
	return readArguments(arguments, references)
}

type commandFile struct {
	Secret   string          `json:"secret"`
	Vectors  []commandVector `json:"vectors"`
	NotFound []commandVector `json:"not_found"`
	Same     []commandPair   `json:"same"`
	Apart    []commandPair   `json:"apart"`
	Unread   []commandVector `json:"unread"`
}

// loadCommandVectors reads the cases the sensor and the plugin also pass.
func loadCommandVectors(t *testing.T) commandFile {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "contracts", "mcp_command_vectors.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file commandFile
	if err := json.Unmarshal(data, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Vectors) == 0 || len(file.NotFound) == 0 || len(file.Same) == 0 || len(file.Apart) == 0 ||
		len(file.Unread) == 0 {
		t.Fatal("contracts/mcp_command_vectors.json holds no cases")
	}
	for _, vectors := range [][]commandVector{file.Vectors, file.Unread} {
		for i := range vectors {
			vectors[i].writeOut()
		}
	}
	return file
}

// writeOut puts what a case repeats into its texts.
func (v *commandVector) writeOut() {
	texts := []*string{&v.Text, v.Shown}
	for i := range v.Args {
		texts = append(texts, &v.Args[i])
	}
	for character, repeated := range v.Times {
		whole := strings.Repeat(repeated[0].(string), int(repeated[1].(float64)))
		for _, text := range texts {
			if text != nil {
				*text = strings.ReplaceAll(*text, character, whole)
			}
		}
	}
	if v.Replaced == nil && v.Shown != nil {
		v.Replaced = *v.Shown
	}
}

// read is readCommand for a case. A client reads the arguments of a command.
func (v commandVector) read(references bool) reading {
	if v.Args == nil {
		return readCommand(v.Text, references)
	}
	return readArguments(v.Args, references)
}

func readArguments(arguments []string, references bool) reading {
	command := strings.Join(arguments, " ")
	return orWithoutArguments(command, func() (string, bool) {
		if len(command) > maxBytes {
			panic(errUnread{})
		}
		r := reader{references: references}
		line := r.line(arguments)
		mustReadAgain(line, references)
		return line, line != command
	})
}

func TestCredentialsOfACommandAreReplaced(t *testing.T) {
	file := loadCommandVectors(t)
	for _, v := range file.Vectors {
		for references, want := range map[bool]any{true: v.Shown, false: v.Replaced} {
			if shown, ok := want.(*string); ok {
				if want = nil; shown != nil {
					want = *shown
				}
			}
			got := v.read(references)
			if want == false {
				if got.read {
					t.Errorf("%s: a reference in an argument that is not read: %+v", v.ID, got)
				}
				continue
			}
			if !got.read || got.changed != (want != nil) || got.changed && got.line != want {
				t.Errorf("%s, references kept %v: %+v, want %q", v.ID, references, got, want)
			}
			if !got.changed {
				continue
			}
			if strings.Contains(got.line, file.Secret) {
				t.Errorf("%s: %q holds the credential", v.ID, got.line)
			}
			if again := readCommand(got.line, references); again.changed || !again.read {
				t.Errorf("%s: %q read once more is %+v", v.ID, got.line, again)
			}
		}
	}
	for _, v := range file.NotFound {
		if got := v.read(true); got.changed {
			t.Errorf("%s: the rule finds something: %q", v.ID, got.line)
		}
	}
}

// A command that cannot be read is shown without its arguments, and no entry can
// be for it.
func TestACommandThatCannotBeReadHasNoArguments(t *testing.T) {
	for _, v := range loadCommandVectors(t).Unread {
		for _, references := range []bool{true, false} {
			if got := v.read(references); got.read || !got.changed || got.line != *v.Shown {
				t.Errorf("%s, references kept %v: %+v, want %q", v.ID, references, got, *v.Shown)
			}
		}
		text := v.Text
		if v.Args != nil {
			if text = strings.Join(v.Args, " "); readCommand(text, true).read {
				continue // it does not say where an argument ends
			}
		}
		// A shown form has no default of a reference.
		if shown := ShownForm(text, KindEntry, ""); !strings.Contains(text, ":-") && !IsUnreadableCommand(shown) ||
			strings.Contains(shown, "SECRET") {
			t.Errorf("%s is shown as %q", v.ID, shown)
		}
		if stored, err := StoredForm(text); !errors.Is(err, ErrUnreadableCommand) {
			t.Errorf("%s is stored as %q, %v", v.ID, stored, err)
		}
		if got, ok := ReplacedForm(stdioPrefix + text); ok {
			t.Errorf("%s has the replaced form %q", v.ID, got)
		}
		if HasQuotedCredential(text) {
			t.Errorf("%s has a credential in quotes", v.ID)
		}
	}
}

func TestACommandWithoutItsArgumentsIsNoServers(t *testing.T) {
	for shown, want := range map[string]bool{
		"stdio://npx <redacted>":               true,
		"stdio://<redacted>":                   true,
		"stdio://npx":                          false,
		"stdio://npx srv --token <redacted>":   false,
		"stdio://npx <redacted> --port 80":     false,
		"named://unidentified/npx <redacted>":  false,
		"https://h.example/<redacted>":         false,
		"stdio://npx https://h.example/?k=abc": false,
	} {
		if got := IsUnreadableCommand(shown); got != want {
			t.Errorf("IsUnreadableCommand(%q) = %v, want %v", shown, got, want)
		}
	}
	for _, typed := range []string{"npx <redacted>", "stdio://npx  \"<redacted>\" ", "<redacted>"} {
		if stored, err := StoredForm(typed); !errors.Is(err, ErrUnreadableCommand) {
			t.Errorf("%q is stored as %q, %v", typed, stored, err)
		}
	}
}

func TestACommandHasNoArgumentsWhenTheRuleFails(t *testing.T) {
	got := orWithoutArguments("npx srv --token sk-SECRET", func() (string, bool) {
		var none []string
		return none[len(none)], true
	})
	if want := (reading{line: "npx <redacted>", changed: true}); got != want {
		t.Errorf("%+v, want %+v", got, want)
	}
}

// An entry is for every server with the same address, so an argument that is
// left out of one must not name another host or be another option.
func TestNothingThatSaysWhereACommandConnectsIsReplaced(t *testing.T) {
	random := rand.New(rand.NewPCG(7, 7))
	pick := func(from ...string) string { return from[random.IntN(len(from))] }
	host := func() string { return pick("h.example", "evil.example", "[::1]") }
	value := func() string {
		return pick("sk-SECRET", "a@b", "a/b", "c:d", "a b", "p;q&r", "$(run)", "Bearer", "Token", "")
	}
	options := []string{"-url=https://o.example/mcp", "-skip-verify", "--port", "--debug=1", "-p", "-H"}
	name := func() string { return pick("--token", "--auth", "-password", "--name", "API_KEY", "--header") }
	address := func() string {
		return pick("https", "http", "postgres", "x") + pick("://", "://", "://", ":", ":/", ":///") +
			pick("", "", value()+"@", value()+":"+value()+"@", value()+"@"+value()+"@") +
			host() + pick("", "", ":80", ":8_0", ":x") + pick("", "/mcp", `\`, `\`+value(), "/"+value()) +
			pick("", "", "@"+host()) + pick("", "?k=", "?k=1&", "#") + value()
	}
	generated := func() []string {
		switch random.IntN(9) {
		case 0:
			return []string{name()}
		case 1:
			return []string{name() + "=" + pick(value(), address())}
		case 2:
			return []string{pick("--header", "-H"), pick("X-Key:", "Authorization: ", "https:") + value()}
		case 3:
			return []string{pick("Bearer", "Basic", "-c", "/c")}
		case 4:
			return []string{value()}
		case 5:
			return []string{pick(options...)}
		case 6:
			return []string{"srv " + name() + " " + value() + " " + address()}
		default:
			return []string{address()}
		}
	}
	read := 0
	for range 4000 {
		command := []string{"srv"}
		for range 1 + random.IntN(5) {
			command = append(command, generated()...)
		}
		got := readArguments(command, false)
		if !got.read {
			if got.line != "srv <redacted>" {
				t.Errorf("%q cannot be read and is %q", command, got.line)
			}
			continue
		}
		read++
		form := strings.Join(command, " ")
		if got.changed {
			form = got.line
		}
		for _, argument := range command {
			if u, err := url.Parse(argument); err == nil && !strings.Contains(strings.ToLower(form), strings.ToLower(u.Hostname())) {
				t.Errorf("%q: the host %q is not in %q", command, u.Hostname(), form)
			}
			if slices.Contains(options, argument) && !slices.Contains(strings.Split(form, " "), argument) {
				t.Errorf("%q: the option %q is not in %q", command, argument, form)
			}
		}
		if again := readCommand(form, false); again.changed || !again.read {
			t.Errorf("%q: %q read once more is %+v", command, form, again)
		}
	}
	if read < 1000 {
		t.Errorf("only %d of the commands could be read", read)
	}
}

// What the API stores for an entry is what a client compares and an event
// shows, and an entry typed as an event shows the address is for that server.
func TestAnEntryForACommandIsStoredWithoutItsCredentials(t *testing.T) {
	file := loadCommandVectors(t)
	for _, v := range file.Vectors {
		text := v.Text
		if v.Args != nil {
			text = strings.Join(v.Args, " ")
			if v.Shown != nil {
				text = *v.Shown
			}
		}
		stored, err := StoredForm(text)
		if err != nil {
			t.Errorf("%s: %v", v.ID, err)
			continue
		}
		if strings.Contains(stored, file.Secret) {
			t.Errorf("%s: stored as %q", v.ID, stored)
		}
		if again, err := StoredForm(stored); err != nil || again != stored {
			t.Errorf("%s: storing %q again gives %q, %v", v.ID, stored, again, err)
		}
		if v.Shown == nil || strings.Contains(v.Text, ":-") {
			continue // the text of a default stands for the reference in a client
		}
		// As a client shows it, whose entry this is then also in the preview.
		if shown := ShownForm(stored, KindEntry, ""); shown != canonicalCommand(*v.Shown) || HasQuotedCredential(stored) {
			t.Errorf("%s: %q is shown as %q, quoted %v", v.ID, stored, shown, HasQuotedCredential(stored))
		}
		want := canonicalCommand(*v.Shown)
		if replaced, ok := v.Replaced.(string); ok && IsForAnyCredential(*v.Shown) {
			want = canonicalCommand(replaced)
		}
		if got := matchForm(stored, KindEntry, nil); show(got) != want {
			t.Errorf("%s: %q matches as %q, want %q", v.ID, stored, show(got), want)
		}
		got, ok := ReplacedForm(ShownForm(stored, KindEntry, ""))
		if replaced, readable := v.Replaced.(string); ok != readable || ok && got != canonicalCommand(replaced) {
			t.Errorf("%s: %q has the replaced form %q, want %v", v.ID, stored, got, v.Replaced)
		}
	}
}

func TestReferencesOfAnEntryAreStoredAsTyped(t *testing.T) {
	for text, want := range map[string]string{
		"npx srv --token ${TOKEN} --dir ${DIR:-a  b}":             "npx srv --token ${TOKEN} --dir ${DIR:-a  b}",
		" stdio://npx  srv --dir ${DIR:-/srv} --token sk-SECRET ": "npx srv --dir ${DIR:-/srv} --token <redacted>",
		"npx srv --token ${TOKEN:-sk-SECRET}":                     "stdio://npx srv --token <redacted>",
		"npx srv --token ${TOKEN} --key sk-SECRET":                "npx srv --token ${TOKEN} --key <redacted>",
		"npx srv --token $TOKEN":                                  "stdio://npx srv --token <redacted>",
		"npx srv --header \"Authorization: Bearer ${TOKEN}\"":     "npx srv --header Authorization: Bearer ${TOKEN}",
		"npx srv --header \"X-Key: <redacted>\"":                  "stdio://npx srv --header X-Key: <redacted>",
		"STDIO://srv \"my dir\" --key 'sk-SECRET'":                "stdio://srv my dir --key <redacted>",
		`sh -c "API_KEY=${API_KEY};srv"`:                          "sh -c API_KEY=${API_KEY};srv",
		`sh -c "srv --header \"X-Key: ${KEY}\""`:                  `sh -c srv --header "X-Key: ${KEY}"`,
		`sh -c srv --header "X-Key: ${KEY}"`:                      `sh -c srv --header "X-Key: ${KEY}"`,
		"npx srv \"my dir\"":                                      "stdio://npx srv \"my dir\"",
	} {
		if got, err := StoredForm(text); err != nil || got != want {
			t.Errorf("StoredForm(%q) = %q, %v, want %q", text, got, err, want)
		}
	}
}

func TestQuotesAroundACredentialKeepAnOlderEntryFromApplying(t *testing.T) {
	for stored, want := range map[string]bool{
		`stdio://npx srv --header "X-Key: sk-SECRET"`:          true,
		`npx srv --dir ${DIR:-a  b} --key 'sk-SECRET'`:         true,
		`stdio://npx srv --header X-Key: sk-SECRET`:            false,
		`npx srv --dir ${DIR:-a  b} --key sk-SECRET`:           false,
		`stdio://npx srv --name "a b"`:                         false,
		`https://h.example/"a b"?token=sk-SECRET`:              false,
		`stdio://npx srv --header "X-Key: <redacted>" --dir x`: true,
	} {
		if got := HasQuotedCredential(stored); got != want {
			t.Errorf("HasQuotedCredential(%q) = %v, want %v", stored, got, want)
		}
	}
}

func TestReplacedFormIsOfACommandOnly(t *testing.T) {
	for _, text := range []string{"https://u:p@h.example/mcp?k=1", "named://claude.ai/--token x", "stdio://npx srv", "${BASE}/mcp"} {
		if got, ok := ReplacedForm(text); ok || strings.Contains(got, redacted) {
			t.Errorf("ReplacedForm(%q) = %q, %v", text, got, ok)
		}
	}
}

func TestCommandsHaveOneAddressOnlyWhenTheyDifferInACredential(t *testing.T) {
	file := loadCommandVectors(t)
	for _, pair := range file.Same {
		one, other := pair.read(0, true), pair.read(1, true)
		if !one.read || !other.read || one.changed && other.changed && one.line != other.line {
			t.Errorf("%s: %+v and %+v", pair.ID, one, other)
		}
	}
	for _, pair := range file.Apart {
		for _, references := range []bool{true, false} {
			one, other := pair.read(0, references), pair.read(1, references)
			if references && !one.read || one.changed && other.read && one.line == other.line {
				t.Errorf("%s: an entry for %+v is for %+v", pair.ID, one, other)
			}
		}
	}
}

// mayBeHidden writes "*" for what an address may leave out: the value of a header,
// what is no place in a URL, and the one word of a credential.
func mayBeHidden(command, words []string) string {
	shown := slices.Clone(command)
	for i, argument := range command {
		before := ""
		if i > 0 {
			before = command[i-1]
		}
		// Not another option, no URL, and not the word of a scheme.
		isWord := argument != "" && argument != "Bearer" && argument[0] != '-' && !strings.HasPrefix(argument, "https:") &&
			!strings.ContainsAny(argument, whitespace)
		name, value, _ := strings.Cut(argument, "=")
		switch {
		case before == "--token" && isWord:
			shown[i] = "*"
		case before == "--header" && strings.HasPrefix(argument, "X-"):
			shown[i] = headerRE.FindString(argument) + "*"
		case (name == "--token" || name == "API_KEY") && slices.Contains(words, value):
			shown[i] = name + "=*"
		case strings.HasPrefix(argument, "https://"):
			u, err := url.Parse(argument)
			if err != nil {
				panic(err)
			}
			shown[i] = u.Host + u.Path
			if u.User != nil {
				shown[i] = "*@" + shown[i]
			}
			for key := range u.Query() {
				shown[i] += "?" + key + "=*"
			}
		}
	}
	return collapse(strings.Join(shown, " "))
}

// Argument for argument, as far as a text says where one ends.
func TestCommandsWithOneAddressAreEqualButForWhatItMayLeaveOut(t *testing.T) {
	random := rand.New(rand.NewPCG(11, 11))
	pick := func(from ...string) string { return from[random.IntN(len(from))] }
	words := []string{"one", "two", "a;b", "sk-9X/y", "{a,b}"}
	lines := []string{
		"srv --port 80", "cd /srv && srv", "API_KEY=${KEY} srv", "API_KEY=${KEY}; srv", "x --token",
		"API_KEY=one srv", "API_KEY=two srv", "API_KEY=one;evil srv", "API_KEY=$(evil) srv",
		`API_KEY="a"x "evil.sh" srv`, "API_KEY=one evil.sh srv", "srv --token one", "one two",
		`srv --token "a"x "https://evil.example/mcp"`, "srv --token\nevil.sh", "srv --token two",
		"srv --token {a,https://evil.example/mcp}", "Bearer one", "Bearer two", "it is so",
	}
	generated := func() []string {
		switch random.IntN(8) {
		case 0:
			return []string{"--token", pick(words...)}
		case 1:
			return []string{"--token"}
		case 2:
			return []string{pick("--token=", "API_KEY=") + pick(words...)}
		case 3:
			return []string{"--header", pick("X-A: ", "X-A:", "X-B: ") + pick("one", "two", "a;b", "a b")}
		case 4:
			return []string{"https://" + pick("", "one@", "two:x@") +
				pick("h.example/", "evil.example/", "h.example/mcp") + pick("", "?k=one", "?k=two", "?l=one")}
		case 5:
			return []string{"-c", pick(lines...)}
		case 6:
			return []string{pick(lines...)}
		default:
			return []string{pick("srv", "main.js", "evil.js", "--port", "-skip-verify", "Bearer", "one", "", `"--token"`)}
		}
	}
	addresses, alike := map[string][]string{}, 0
	for range 10_000 {
		command := []string{"sh"}
		for range 1 + random.IntN(3) {
			command = append(command, generated()...)
		}
		got := readArguments(command, false)
		if !got.read {
			continue
		}
		address := collapse(strings.Join(command, " "))
		if got.changed {
			address = collapse(got.line)
		}
		first, known := addresses[address]
		if !known {
			addresses[address] = command
			continue
		}
		if alike++; mayBeHidden(command, words) != mayBeHidden(first, words) {
			t.Fatalf("%q is the address of %q and of %q", address, first, command)
		}
	}
	if alike < 1000 {
		t.Errorf("only %d commands had the address of another", alike)
	}
}

// An operator waits for it, and the clients, where it is the same, hold up a
// request. It takes some milliseconds; the bound has room for a machine that does
// other things, and not for a time that grows with the square.
func TestTheLongestCommandIsReadQuickly(t *testing.T) {
	if raceEnabled {
		t.Skip("the race detector makes the reading many times slower")
	}
	for _, text := range []string{
		"a", "a ", "a:", "a=", "${A}", "${A:-", `"a `, "--token ", "--token a ", "bearer a ", "-aB ", "-c ",
		"x://", "x://a:b ", "x://a?b ", `x://a\@`, "sh -c ", "'a ", "a=b ",
	} {
		longest := "--port 80 " + strings.Repeat(text, (maxBytes-30)/len(text))
		started := time.Now()
		readCommand(longest, true)
		readArguments([]string{"srv", longest}, true)
		if took := time.Since(started); took > 5*time.Second {
			t.Errorf("%q repeated took %v", text, took)
		}
	}
}
