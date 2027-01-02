package mcpidentity

import (
	"encoding/json"
	"os"
	"path/filepath"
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
	if len(file.Vectors) == 0 || len(file.NotFound) == 0 || len(file.Same) == 0 || len(file.Apart) == 0 {
		t.Fatal("contracts/mcp_command_vectors.json holds no cases")
	}
	for i, v := range file.Vectors {
		if v.Replaced == nil {
			file.Vectors[i].Replaced = v.Shown
		}
	}
	return file
}

// read is withoutCredentials for a case: its arguments once as they are, and
// then the text of them, as a client reads them.
func (v commandVector) read(references bool) *string {
	command, found := v.Text, false
	if v.Args != nil {
		command = strings.Join(v.Args, " ")
		if line, ok := rewritten(command, v.Args, references); ok {
			command, found = line, true
		}
	}
	if line, again := withoutCredentials(command, references); again {
		return &line
	}
	if !found {
		return nil
	}
	return &command
}

func TestCredentialsOfACommandAreReplaced(t *testing.T) {
	file := loadCommandVectors(t)
	for _, v := range file.Vectors {
		for references, want := range map[bool]*string{true: v.Shown, false: v.Replaced} {
			got := v.read(references)
			if show(got) != show(want) {
				t.Errorf("%s, references kept %v: %q, want %q", v.ID, references, show(got), show(want))
			}
			if got == nil {
				continue
			}
			if strings.Contains(*got, file.Secret) {
				t.Errorf("%s: %q holds the credential", v.ID, *got)
			}
			if again, ok := withoutCredentials(*got, references); ok {
				t.Errorf("%s: %q read once more is %q", v.ID, *got, again)
			}
		}
	}
	for _, v := range file.NotFound {
		if got := v.read(true); got != nil {
			t.Errorf("%s: the rule finds something: %q", v.ID, *got)
		}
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
		}
	}
}

// The time grows with the length of a command and not with its square: twelve
// times this much text would take minutes.
func TestALongCommandIsReadInOneGo(t *testing.T) {
	for _, text := range []string{"a", "a:", "${A}", `"a `, `a="`, "--token ", "bearer ", "x://", "x://a:b", "x://a?b&", "- ", "'a "} {
		started := time.Now()
		withoutCredentials(strings.Repeat(text, 100_000/len(text)), true)
		if took := time.Since(started); took > 20*time.Second {
			t.Errorf("%q repeated took %v", text, took)
		}
	}
}
