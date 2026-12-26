package agentfiles

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// Every case of contracts/server_urls.json, the cases the sensor, the
// plugin and the playground agree on: flightdeck connect compares the
// saved server with the one asked for by the same rule.
func TestServerBase_Contract(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "contracts", "server_urls.json"))
	if err != nil {
		t.Fatal(err)
	}
	var contract struct {
		Cases []struct {
			Value, Ingest, API, Why string
		} `json:"cases"`
	}
	if err := json.Unmarshal(data, &contract); err != nil {
		t.Fatal(err)
	}
	if len(contract.Cases) == 0 {
		t.Fatal("the contract has no cases")
	}
	for _, c := range contract.Cases {
		base := ServerBase(c.Value)
		if got := base + "/ingest"; got != c.Ingest {
			t.Errorf("%s: ServerBase(%q) = %q, so the ingestion URL is %q; want %q", c.Why, c.Value, base, got, c.Ingest)
		}
		if got := base + "/api"; got != c.API {
			t.Errorf("%s: ServerBase(%q) gives the API URL %q; want %q", c.Why, c.Value, got, c.API)
		}
	}
}

func TestSameServer(t *testing.T) {
	same := [][2]string{
		{"http://localhost:4000/", "http://localhost:4000"},
		{"http://localhost:4000/ingest", "http://localhost:4000"},
		{"HTTP://LocalHost:4000/ingest/", "http://localhost:4000"},
		{"https://flightdeck.example.com:443/fd/ingest", "https://flightdeck.example.com/fd"},
		{"", "http://localhost:4000/ingest"},
		{"", ""},
	}
	for _, c := range same {
		if !SameServer(c[0], c[1]) || !SameServer(c[1], c[0]) {
			t.Errorf("SameServer(%q, %q) = false; want true", c[0], c[1])
		}
	}
	different := [][2]string{
		{"http://localhost:4000", "http://localhost:4100"},
		{"http://localhost:4000", "https://localhost:4000"},
		{"https://example.com/fd", "https://example.com/FD"},
		{"", "https://flightdeck.example.com"},
	}
	for _, c := range different {
		if SameServer(c[0], c[1]) {
			t.Errorf("SameServer(%q, %q) = true; want false", c[0], c[1])
		}
	}
}
