package identity

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// identityVectors is contracts/identity_vectors.json, generated from the
// Python sensor; the plugin's tests read the same file.
type identityVectors struct {
	Namespace string `json:"namespace_flightdeck"`
	UUID5     []struct {
		Namespace string `json:"namespace"`
		Name      string `json:"name"`
		UUID      string `json:"uuid"`
	} `json:"uuid5"`
	AgentID []struct {
		AgentType  string  `json:"agent_type"`
		User       string  `json:"user"`
		Hostname   string  `json:"hostname"`
		ClientType string  `json:"client_type"`
		AgentName  string  `json:"agent_name"`
		AgentRole  *string `json:"agent_role"`
		Want       string  `json:"agent_id"`
	} `json:"agent_id"`
	RoleTrim []rune `json:"role_trim_code_points"`
}

// TrimRole removes exactly the characters the sensor's str.strip()
// removes, over every code point.
func TestTrimRoleIsStrStrip(t *testing.T) {
	want := map[rune]bool{}
	for _, r := range loadVectors(t).RoleTrim {
		want[r] = true
	}
	if len(want) == 0 {
		t.Fatal("no role_trim_code_points in the vectors")
	}
	for r := rune(0); r <= 0x10FFFF; r++ {
		if r >= 0xD800 && r <= 0xDFFF {
			continue
		}
		if got := TrimRole("a"+string(r)) == "a"; got != want[r] {
			t.Errorf("U+%04X trimmed=%v, str.strip() trims=%v", r, got, want[r])
		}
	}
}

func loadVectors(t *testing.T) identityVectors {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "contracts", "identity_vectors.json"))
	if err != nil {
		t.Fatalf("read contracts/identity_vectors.json: %v", err)
	}
	var v identityVectors
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatalf("parse identity vectors: %v", err)
	}
	if len(v.UUID5) == 0 || len(v.AgentID) == 0 {
		t.Fatal("identity vectors are empty")
	}
	return v
}

func TestNamespaceMatchesTheVectors(t *testing.T) {
	if got := loadVectors(t).Namespace; got != NamespaceFlightdeck {
		t.Fatalf("namespace %s, vectors say %s", NamespaceFlightdeck, got)
	}
}

func TestUUID5MatchesTheSensor(t *testing.T) {
	for _, v := range loadVectors(t).UUID5 {
		if got := UUID5(v.Namespace, v.Name); got != v.UUID {
			t.Errorf("UUID5(%s, %q) = %s, want %s", v.Namespace, v.Name, got, v.UUID)
		}
	}
}

// Every coding agent in the client type registry has a session, a
// sub-agent and an event of that session among the vectors, so an agent
// added to the registry cannot go without them. Claude Code keeps names
// of its own.
func TestEveryCodingAgentHasVectors(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "contracts", "client_types.json"))
	if err != nil {
		t.Fatal(err)
	}
	var registry struct {
		ClientTypes []struct {
			ID        string `json:"id"`
			AgentType string `json:"agent_type"`
		} `json:"client_types"`
	}
	if err := json.Unmarshal(raw, &registry); err != nil {
		t.Fatal(err)
	}
	vectors := loadVectors(t).UUID5
	checked := 0
	for _, c := range registry.ClientTypes {
		if c.AgentType != "coding" || c.ID == "claude_code" {
			continue
		}
		checked++
		prefix := "flightdeck://" + strings.ReplaceAll(c.ID, "_", "-")
		var sessions []string
		events := 0
		for _, v := range vectors {
			if v.Namespace != NamespaceFlightdeck {
				continue
			}
			if s, ok := strings.CutPrefix(v.Name, prefix+"/session/"); ok {
				sessions = append(sessions, s)
			}
			if len(sessions) > 0 && strings.HasPrefix(v.Name, prefix+"/event/"+sessions[0]+"/") {
				events++
			}
		}
		if len(sessions) != 2 || events != 1 {
			t.Errorf("%s: %d session names and %d events of the first, want a session, a sub-agent and one event",
				c.ID, len(sessions), events)
		}
	}
	if checked == 0 {
		t.Fatal("no coding agent in the client type registry")
	}
}

// The three name functions give the names of the vectors, one of each kind
// per agent. The agents' own ids are the ones the vectors were made with.
func TestNamesOfTheCodingAgents(t *testing.T) {
	want := map[string]string{}
	for _, v := range loadVectors(t).UUID5 {
		if v.Namespace == NamespaceFlightdeck {
			want[v.Name] = v.UUID
		}
	}
	const (
		gemini  = "5b0f3c9e-61d7-4a28-b3f4-7e9a1c2d5f80"
		copilot = "c7d2e4f6-1a3b-4c5d-8e9f-0a1b2c3d4e5f"
	)
	for name, id := range map[string]string{
		SessionName("codex", "019b51c4-7d20-7a31-9c55-2f4e6a8b0c1d"):                                        "fd23726e-328c-512f-b91d-73282c33b057",
		SessionName("codex", "019b51c4-9e42-7f06-8a17-5d3c1b2a4f60"):                                        "ccdb1e23-f8c6-52dd-b454-37554b3e2f40",
		SessionName("opencode", "ses_2abddfa01ffeQm4TzK8wPn6RsV"):                                           "45ff874e-eac7-5cc3-beec-cdfdc93f09f8",
		SessionName("cursor", "bc-9d8c7b6a-5f4e-4d3c-a2b1-0f9e8d7c6b5a"):                                    "795af8d0-98e7-5258-93fb-399a7cadf5f7",
		SessionName("gemini-cli", gemini):                                                                   "bfee259d-f98e-52a8-9d29-f2e1f59d3a2d",
		SubAgentName("gemini-cli", gemini, "k3x9qa"):                                                        "bcbf4232-96c9-54e3-8e77-8346345bf361",
		SessionName("copilot", copilot):                                                                     "89233019-7e47-56eb-b1c5-5b3ba806f1f0",
		SubAgentName("copilot", copilot, "a8f764e3-4afa-4be0-99f9-f8aee5d00134"):                            "328d1f43-19d0-5ab0-a816-d51026d2bc49",
		EventName("copilot", copilot, "3f9b8a70-52c1-4d6e-9b04-6e1d7c8f2a35/tool_call"):                     "3322e03d-2cb4-5da8-b274-071f83fc6fb9",
		EventName("opencode", "ses_2abddfa01ffeQm4TzK8wPn6RsV", "evt_2abddfa1c001pT7uVx3YzA9bCd/post_call"): "7b90b467-068e-5478-926c-4d411201e26b",
	} {
		if want[name] != id {
			t.Errorf("%s is not the vector of %s", name, id)
		}
		if got := UUID5(NamespaceFlightdeck, name); got != id {
			t.Errorf("the id of %s = %s, want %s", name, got, id)
		}
	}
}

func TestAgentIDMatchesTheSensor(t *testing.T) {
	for _, v := range loadVectors(t).AgentID {
		role := ""
		if v.AgentRole != nil {
			role = *v.AgentRole
		}
		got := AgentID(v.AgentType, v.User, v.Hostname, v.ClientType, v.AgentName, role)
		if got != v.Want {
			t.Errorf("AgentID(%s, %s, %s, %s, %s, %q) = %s, want %s",
				v.AgentType, v.User, v.Hostname, v.ClientType, v.AgentName, role, got, v.Want)
		}
	}
}

// The role is the sixth segment only when it is not blank, so a blank
// role and no role are the same agent and a real role is another.
func TestAgentIDRoleSegment(t *testing.T) {
	root := AgentID("coding", "u", "h", "claude_code", "u@h", "")
	if AgentID("coding", "u", "h", "claude_code", "u@h", " \t ") != root {
		t.Error("a blank role must collapse to the five-segment id")
	}
	if AgentID("coding", "u", "h", "claude_code", "u@h", "Explore") == root {
		t.Error("a role must change the id")
	}
	if AgentID("coding", "u", "h", "claude_code", "u@h", " Explore ") !=
		AgentID("coding", "u", "h", "claude_code", "u@h", "Explore") {
		t.Error("the role is trimmed")
	}
}

func TestUUID5PanicsOnABadNamespace(t *testing.T) {
	defer func() {
		if recover() == nil {
			t.Fatal("UUID5 accepted a namespace that is not a UUID")
		}
	}()
	UUID5("not-a-uuid", "x")
}
