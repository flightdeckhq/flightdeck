package mcpidentity

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

type vector struct {
	ID         string            `json:"id"`
	Kind       Kind              `json:"kind"`
	Text       string            `json:"text"`
	Env        map[string]string `json:"env"`
	MatchForm  *string           `json:"match_form"`
	ShownForm  string            `json:"shown_form"`
	StoredForm *string           `json:"stored_form"`
}

type vectorFile struct {
	ServerName   string            `json:"server_name"`
	Env          map[string]string `json:"env"`
	Secret       string            `json:"secret"`
	Vectors      []vector          `json:"vectors"`
	OlderEntries []struct {
		ID        string   `json:"id"`
		Stored    string   `json:"stored"`
		StandsFor []string `json:"stands_for"`
	} `json:"older_entries"`
	Fingerprints []struct {
		ID, Address, Name, Full, Short string
	} `json:"fingerprints"`
}

// loadVectors reads the cases the sensor and the plugin also pass.
func loadVectors(t *testing.T) vectorFile {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "contracts", "mcp_identity_vectors.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file vectorFile
	if err := json.Unmarshal(data, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Vectors) == 0 || len(file.OlderEntries) == 0 || len(file.Fingerprints) == 0 {
		t.Fatal("contracts/mcp_identity_vectors.json holds no cases")
	}
	for i, v := range file.Vectors {
		if v.Env == nil {
			file.Vectors[i].Env = file.Env
		}
	}
	return file
}

func lookupIn(env map[string]string) LookupEnv {
	return func(name string) (string, bool) {
		value, ok := env[name]
		return value, ok
	}
}

// matchForm is MatchForm with nil for an unreadable URL, as in the vectors.
func matchForm(text string, kind Kind, env map[string]string) *string {
	form, ok := MatchForm(text, kind, lookupIn(env))
	if !ok {
		return nil
	}
	return &form
}

func show(s *string) string {
	if s == nil {
		return "<none>"
	}
	return *s
}

func TestVectors(t *testing.T) {
	file := loadVectors(t)
	for _, v := range file.Vectors {
		t.Run(v.ID, func(t *testing.T) {
			if got := matchForm(v.Text, v.Kind, v.Env); show(got) != show(v.MatchForm) {
				t.Errorf("match form = %q, want %q", show(got), show(v.MatchForm))
			}
			if got := ShownForm(v.Text, v.Kind, file.ServerName); got != v.ShownForm {
				t.Errorf("shown form = %q, want %q", got, v.ShownForm)
			}
			if v.Kind != KindEntry {
				return
			}
			got, err := StoredForm(v.Text)
			if v.StoredForm == nil {
				if err == nil {
					t.Errorf("stored form = %q, want an error", got)
				}
				return
			}
			if err != nil || got != *v.StoredForm {
				t.Errorf("stored form = %q, %v, want %q", got, err, *v.StoredForm)
			}
		})
	}
}

func TestShownFormNeverHoldsAVariablesValue(t *testing.T) {
	file := loadVectors(t)
	for _, v := range file.Vectors {
		if shown := ShownForm(v.Text, v.Kind, file.ServerName); strings.Contains(shown, file.Secret) {
			t.Errorf("%s: shown form %q holds the secret", v.ID, shown)
		}
	}
}

// An entry read back from the database is the entry that was typed: it
// matches the same servers, is shown the same and is stored the same.
func TestStoredFormStandsForTheTypedText(t *testing.T) {
	file := loadVectors(t)
	for _, v := range file.Vectors {
		stored, err := StoredForm(v.Text)
		if v.Kind != KindEntry || err != nil {
			continue
		}
		if again, err := StoredForm(stored); err != nil || again != stored {
			t.Errorf("%s: storing %q again gives %q, %v", v.ID, stored, again, err)
		}
		if got := matchForm(stored, KindEntry, v.Env); show(got) != show(v.MatchForm) {
			t.Errorf("%s: %q matches as %q, the typed text as %q", v.ID, stored, show(got), show(v.MatchForm))
		}
		if got := ShownForm(stored, KindEntry, file.ServerName); got != v.ShownForm {
			t.Errorf("%s: %q is shown as %q, the typed text as %q", v.ID, stored, got, v.ShownForm)
		}
	}
}

func TestEntryTexts(t *testing.T) {
	for _, v := range loadVectors(t).OlderEntries {
		if got := EntryTexts(v.Stored); !slices.Equal(got, v.StandsFor) {
			t.Errorf("%s: EntryTexts(%q) = %q, want %q", v.ID, v.Stored, got, v.StandsFor)
		}
	}
}

// Whoever may read the policies reads what is stored. The one exception is a
// default, which is kept as typed: cut, it would name another server.
func TestStoredFormHoldsNoCredentialOfAURL(t *testing.T) {
	file := loadVectors(t)
	for _, v := range file.Vectors {
		stored, err := StoredForm(v.Text)
		holds := err == nil && strings.Contains(stored, file.Secret)
		if want := v.ID == "entry-ref-default-holds-user-info"; holds != want {
			t.Errorf("%s: stored form %q holds the secret: %v, want %v", v.ID, stored, holds, want)
		}
	}
}

// The API's own environment is not the agent's.
func TestNeitherStoredNorShownFormReadsTheEnvironment(t *testing.T) {
	t.Setenv("FLIGHTDECK_TEST_VALUE", "sk-SECRET")
	for _, text := range []string{
		"https://h.example/${FLIGHTDECK_TEST_VALUE}",
		"npx srv ${FLIGHTDECK_TEST_VALUE} $FLIGHTDECK_TEST_VALUE",
	} {
		stored, err := StoredForm(text)
		if err != nil || strings.Contains(stored, "sk-SECRET") {
			t.Errorf("StoredForm(%q) = %q, %v", text, stored, err)
		}
		if shown := ShownForm(text, KindEntry, ""); strings.Contains(shown, "sk-SECRET") {
			t.Errorf("ShownForm(%q) = %q", text, shown)
		}
	}
}

func TestStoredFormErrors(t *testing.T) {
	for text, want := range map[string]error{
		"https://exämple.com/mcp":           ErrUnreadableURL,
		"https://exämple.com/${TENANT}/mcp": ErrUnreadableURL,
		"https:/${HOST}/mcp":                ErrUnreadableURL,
		// As version 0.11 and earlier stored https://[::1]:8080/mcp.
		"https://::1:8080/mcp": ErrUnreadableURL,
		"named://unreadable/x": ErrNamedAddress,
		"named://example/x":    ErrNamedAddress,
		"named://openai/":      ErrNamedAddress,
	} {
		if got, err := StoredForm(text); !errors.Is(err, want) {
			t.Errorf("StoredForm(%q) = %q, %v, want %v", text, got, err, want)
		}
	}
	for authority := range namedAuthorities {
		if !strings.Contains(ErrNamedAddress.Error(), authority) {
			t.Errorf("the refusal of a named address does not list %q", authority)
		}
	}
}

func TestUnreadableURLIsShownUnderTheServersName(t *testing.T) {
	for name, want := range map[string]string{
		"":               "named://unreadable/unnamed",
		"  Maps \t two ": "named://unreadable/Maps two",
	} {
		got := ShownForm("https://u:p@exämple.com/mcp", KindURL, name)
		if got != want {
			t.Errorf("shown form for server %q = %q, want %q", name, got, want)
		}
		if !IsUnreadable(got) {
			t.Errorf("IsUnreadable(%q) = false", got)
		}
	}
	if IsUnreadable("https://unreadable/x") || IsUnreadable("named://claude.ai/unreadable/x") {
		t.Error("IsUnreadable is true for an address that was read")
	}
}

func TestEntryMayBeURL(t *testing.T) {
	for text, want := range map[string]bool{
		"https://h.example/mcp":                   true,
		"https://exämple.com/mcp":                 true,
		"stdio://wss://h.example/mcp":             true,
		"${BASE:-https://h.example}/mcp":          true,
		"${BASE}/mcp":                             true,
		"stdio://${BASE}/mcp":                     true,
		"HTTP${S}://h.example/mcp":                true,
		"ws${S}://h.example/mcp":                  true,
		"node${VERSION} server.js":                false,
		"${HOME:-/root}/bin/server":               false,
		"npx server ${HOME}":                      false,
		"named://claude.ai/https://h.example/mcp": false,
	} {
		if got := EntryMayBeURL(text); got != want {
			t.Errorf("EntryMayBeURL(%q) = %v, want %v", text, got, want)
		}
	}
}

func TestFingerprints(t *testing.T) {
	for _, v := range loadVectors(t).Fingerprints {
		if got := Fingerprint(v.Address, v.Name); got != v.Full {
			t.Errorf("%s: Fingerprint = %s, want %s", v.ID, got, v.Full)
		}
		if got := FingerprintShort(v.Address, v.Name); got != v.Short {
			t.Errorf("%s: FingerprintShort = %s, want %s", v.ID, got, v.Short)
		}
	}
}

func TestFingerprintSeparatorPreventsCollision(t *testing.T) {
	if Fingerprint("https://a.com", "bservice") == Fingerprint("https://a.combservice", "") {
		t.Error("fingerprints collided despite distinct (address, name) pairs")
	}
}
