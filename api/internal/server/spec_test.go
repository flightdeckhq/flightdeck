package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	apidocs "github.com/flightdeckhq/flightdeck/api/docs"
	"github.com/flightdeckhq/flightdeck/api/internal/auth"
	"github.com/flightdeckhq/flightdeck/api/internal/store"
	"github.com/flightdeckhq/flightdeck/api/internal/ws"
	"github.com/flightdeckhq/flightdeck/storage"
)

type apiSpec struct {
	Host     string                `json:"host"`
	BasePath string                `json:"basePath"`
	Security []map[string][]string `json:"security"`
	Paths    map[string]map[string]struct {
		Parameters []struct {
			Name        string `json:"name"`
			In          string `json:"in"`
			Description string `json:"description"`
		} `json:"parameters"`
		Responses map[string]json.RawMessage `json:"responses"`
	} `json:"paths"`
	SecurityDefinitions map[string]struct {
		Type string `json:"type"`
		Name string `json:"name"`
		In   string `json:"in"`
	} `json:"securityDefinitions"`
}

func loadSpec(t *testing.T) apiSpec {
	t.Helper()
	var spec apiSpec
	if err := json.Unmarshal(apidocs.SwaggerJSON, &spec); err != nil {
		t.Fatalf("decode swagger.json: %v", err)
	}
	return spec
}

// "Try it out" in the Swagger UI sends its request to the spec's host
// and base path. With no host named it is the origin that served the UI,
// whatever that is, and the base path must be one the server answers.
// The spec also names the header the token goes in, or every call would
// be refused 401.
func TestSpecSendsRequestsToTheServerThatServesIt(t *testing.T) {
	spec := loadSpec(t)
	if spec.Host != "" {
		t.Errorf("the spec names the host %q; the UI must call the origin it was served from", spec.Host)
	}
	srv := httptest.NewServer(NewForTesting(":0", nil, nil, "*", nil).Handler)
	defer srv.Close()
	resp, err := srv.Client().Get(srv.URL + spec.BasePath + "/health")
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if spec.BasePath != publicPathPrefix || resp.StatusCode != http.StatusOK {
		t.Errorf("GET %s/health: %d; want the base path %s and 200", spec.BasePath, resp.StatusCode, publicPathPrefix)
	}

	if len(spec.Security) != 1 {
		t.Fatalf("security = %v, want one requirement", spec.Security)
	}
	for name := range spec.Security[0] {
		if d := spec.SecurityDefinitions[name]; d.Type != "apiKey" || d.In != "header" || d.Name != "Authorization" {
			t.Errorf("securityDefinitions[%q] = %+v, want the Authorization header", name, d)
		}
	}
}

// Every runtime-context key the session list filters on is a query
// parameter in the spec.
func TestSessionContextFiltersAreInTheSpec(t *testing.T) {
	documented := map[string]bool{}
	for _, p := range loadSpec(t).Paths["/v1/sessions"]["get"].Parameters {
		documented[p.Name] = p.In == "query"
	}
	for _, key := range store.AllowedContextFilterKeys {
		if !documented[key] {
			t.Errorf("GET /v1/sessions filters on %s, which the spec does not name", key)
		}
	}
}

// The values the session list's originating_call_context filter documents
// are the ones clients send: the sensor's own list, which holds the
// plugin's single value.
func TestOriginatingCallContextValuesAreInTheSpec(t *testing.T) {
	src, err := os.ReadFile("../../../sensor/flightdeck_sensor/core/types.py")
	if err != nil {
		t.Fatal(err)
	}
	list := regexp.MustCompile(`(?s)\nOriginatingCallContext = Literal\[(.*?)\]`).FindSubmatch(src)
	if list == nil {
		t.Fatal("the sensor no longer declares OriginatingCallContext")
	}
	var sent []string
	for _, m := range regexp.MustCompile(`"(\w+)"`).FindAllSubmatch(list[1], -1) {
		sent = append(sent, string(m[1]))
	}
	for _, p := range loadSpec(t).Paths["/v1/sessions"]["get"].Parameters {
		if p.Name != "originating_call_context" {
			continue
		}
		_, vocabulary, _ := strings.Cut(p.Description, "Vocabulary: ")
		documented := strings.Split(strings.TrimSuffix(vocabulary, "."), ", ")
		slices.Sort(documented)
		slices.Sort(sent)
		if !slices.Equal(documented, sent) {
			t.Errorf("documented %v, sent %v", documented, sent)
		}
		return
	}
	t.Error("GET /v1/sessions documents no originating_call_context")
}

// Every answer the stream route gives a request that is not a WebSocket
// handshake, or that comes while the hub is not listening, is in the
// spec.
func TestStreamRefusalsAreInTheSpec(t *testing.T) {
	documented := loadSpec(t).Paths["/v1/stream"]["get"].Responses
	hub := ws.NewHub(nil)
	go hub.Run(t.Context())
	go hub.ListenNotify(t.Context(), storage.NewInProcessBus())
	noAuth := httptest.NewServer(NewForTesting(":0", nil, hub, "*", nil).Handler)
	defer noAuth.Close()
	withAuth := httptest.NewServer(New(":0", nil, nil, auth.NewValidator(nil), "*", nil).Handler)
	defer withAuth.Close()

	for name, tc := range map[string]struct {
		url    string
		header map[string]string
		want   int
	}{
		"a plain GET":                 {noAuth.URL, nil, http.StatusBadRequest},
		"an upgrade to nothing named": {noAuth.URL, map[string]string{"Connection": "Upgrade"}, http.StatusUpgradeRequired},
		"another WebSocket version": {noAuth.URL, map[string]string{"Connection": "Upgrade", "Upgrade": "websocket",
			"Sec-WebSocket-Version": "8"}, http.StatusBadRequest},
		"no key": {noAuth.URL, map[string]string{"Connection": "Upgrade", "Upgrade": "websocket",
			"Sec-WebSocket-Version": "13"}, http.StatusBadRequest},
		"no token": {withAuth.URL, nil, http.StatusUnauthorized},
	} {
		t.Run(name, func(t *testing.T) {
			req, err := http.NewRequest(http.MethodGet, tc.url+"/api/v1/stream", nil)
			if err != nil {
				t.Fatal(err)
			}
			for k, v := range tc.header {
				req.Header.Set(k, v)
			}
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			_ = resp.Body.Close()
			if resp.StatusCode != tc.want {
				t.Errorf("status %d, want %d", resp.StatusCode, tc.want)
			}
			if _, ok := documented[strconv.Itoa(resp.StatusCode)]; !ok {
				t.Errorf("status %d is not in the spec", resp.StatusCode)
			}
		})
	}

	// The request has run out of time already, so the wait for the hub is
	// over at once. One the client cancelled would get no answer.
	ended, cancel := context.WithDeadline(t.Context(), time.Unix(0, 0))
	defer cancel()
	w := httptest.NewRecorder()
	NewForTesting(":0", nil, ws.NewHub(nil), "*", nil).Handler.ServeHTTP(w,
		httptest.NewRequestWithContext(ended, http.MethodGet, "/api/v1/stream", nil))
	if w.Code != http.StatusServiceUnavailable {
		t.Errorf("a hub that is not listening: status %d, want 503", w.Code)
	}
	if _, ok := documented[strconv.Itoa(w.Code)]; !ok {
		t.Errorf("status %d is not in the spec", w.Code)
	}
}
