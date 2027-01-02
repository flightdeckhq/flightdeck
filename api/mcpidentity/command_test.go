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
	ID       string   `json:"id"`
	Text     string   `json:"text"`
	Args     []string `json:"args"`
	Shown    *string  `json:"shown"`
	Replaced *string  `json:"replaced"`
	// Times says what a character in the texts stands for: a text and how
	// often it is repeated.
	Times map[string][2]any `json:"times"`
}

type commandPair struct {
	ID       string
	Commands [2]string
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
	texts := []*string{&v.Text, v.Shown, v.Replaced}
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
	if v.Replaced == nil {
		v.Replaced = v.Shown
	}
}

// read is readCommand for a case. A client reads its arguments once as they are,
// and then the text of them.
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
		if !r.held || line == command {
			return withoutCredentials(command, references)
		}
		if again, ok := withoutCredentials(line, references); ok {
			line = again
		}
		return line, true
	})
}

func TestCredentialsOfACommandAreReplaced(t *testing.T) {
	file := loadCommandVectors(t)
	for _, v := range file.Vectors {
		for references, want := range map[bool]*string{true: v.Shown, false: v.Replaced} {
			got := v.read(references)
			if !got.read || got.changed != (want != nil) || got.changed && got.line != *want {
				t.Errorf("%s, references kept %v: %+v, want %q", v.ID, references, got, show(want))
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
		if shown := ShownForm(text, KindEntry, ""); !IsUnreadableCommand(shown) || strings.Contains(shown, "SECRET") {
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
		"stdio://bearer <redacted>":            false, // a program of this name
		"named://unidentified/npx <redacted>":  false,
		"https://h.example/<redacted>":         false,
		"stdio://--token <redacted>":           false,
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
	if read < 3000 {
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
		want := canonicalCommand(*v.Replaced)
		if !IsForAnyCredential(*v.Shown) {
			want = canonicalCommand(*v.Shown) // a reference only, without its quotes
		}
		if got := matchForm(stored, KindEntry, nil); show(got) != want {
			t.Errorf("%s: %q matches as %q, want %q", v.ID, stored, show(got), want)
		}
		want = canonicalCommand(*v.Replaced)
		if got, ok := ReplacedForm(ShownForm(stored, KindEntry, "")); !ok || got != want {
			t.Errorf("%s: %q has the replaced form %q, want %q", v.ID, stored, got, want)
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
		"STDIO://srv \"my dir\" --key 'sk-SECRET and more'":       "stdio://srv my dir --key <redacted>",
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
	for want, pairs := range map[bool][]commandPair{true: file.Same, false: file.Apart} {
		for _, pair := range pairs {
			one, other := ShownForm(pair.Commands[0], KindCommand, ""), ShownForm(pair.Commands[1], KindCommand, "")
			if (one == other) != want {
				t.Errorf("%s: %q and %q", pair.ID, one, other)
			}
			if first, ok := ReplacedForm(one); !want && ok {
				if second, _ := ReplacedForm(other); first == second {
					t.Errorf("%s: both have the replaced form %q", pair.ID, first)
				}
			}
		}
	}
}

// quickest is how long a command takes to read at best: the machine does other
// things too.
func quickest(command string) time.Duration {
	best := time.Hour
	for range 3 {
		started := time.Now()
		readCommand(command, true)
		best = min(best, time.Since(started))
	}
	return best
}

// An operator waits for it, and the clients, where it is the same, hold up a
// request. Without the limits some of these took seconds.
func TestTheLongestCommandIsReadQuickly(t *testing.T) {
	const allowed = 500 * time.Millisecond
	for _, text := range []string{
		"a", "a ", "a:", "a=", "${A}", "${A:-", `"a `, "--token ", "--token a ", "bearer a ", "-aB ", "-c ",
		"x://", "x://a:b ", "x://a?b ", `x://a\@`, "$(a ", "'a ", "a=b ",
	} {
		longest := "--token x " + strings.Repeat(text, (maxBytes-30)/len(text)) + `'"'a'"'`
		if took := quickest(longest); took > allowed {
			t.Errorf("%q repeated took %v", text, took)
		}
	}
	for _, text := range []string{`" ' `, "a=", "${A:-", `'"`} {
		if took := quickest("srv " + strings.Repeat(text, 100_000/len(text))); took > allowed {
			t.Errorf("%q repeated past the limits took %v", text, took)
		}
	}
}
