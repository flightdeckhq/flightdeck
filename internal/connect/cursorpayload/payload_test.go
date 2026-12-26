package cursorpayload

import (
	"encoding/json"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
)

const fixtures = "../../../tests/fixtures/agents"

// manifest is what these tests read of a scenario's manifest.json.
type manifest struct {
	Source      string
	Origin      string
	WrittenFrom []struct{ Page, Read string } `json:"written_from"`
	Assumed     []string
}

const bySource = "written from source"

// scenarios returns every committed scenario of Cursor.
func scenarios(t *testing.T) map[string]manifest {
	t.Helper()
	dirs, err := filepath.Glob(filepath.Join(fixtures, "cursor-*", "*"))
	if err != nil || len(dirs) == 0 {
		t.Fatalf("no fixtures of Cursor: %v", err)
	}
	found := map[string]manifest{}
	for _, dir := range dirs {
		var m manifest
		b, err := os.ReadFile(filepath.Join(dir, "manifest.json"))
		if err == nil {
			err = json.Unmarshal(b, &m)
		}
		if err != nil {
			t.Fatal(err)
		}
		found[dir] = m
	}
	return found
}

func read(t *testing.T, dir string) []Hook {
	t.Helper()
	hooks, err := Read(filepath.Join(dir, File))
	if err != nil || len(hooks) == 0 {
		t.Fatalf("%s: %d hooks, %v", dir, len(hooks), err)
	}
	return hooks
}

func object2(t *testing.T, b []byte) map[string]any {
	t.Helper()
	v, err := decode(b)
	if err != nil {
		t.Fatal(err)
	}
	m, ok := v.(map[string]any)
	if !ok {
		t.Fatalf("not an object: %T", v)
	}
	return m
}

// outside names the fields of a payload that hold more than the list lets
// them, never what they hold.
func outside(t *testing.T, r Reducer, payload []byte) []string {
	t.Helper()
	reduced, err := r.Payload(payload)
	if err != nil {
		return []string{err.Error()}
	}
	is, may := object2(t, payload), object2(t, reduced)
	event, _ := is["hook_event_name"].(string)
	var out []string
	if events[event] == nil {
		out = append(out, "a hook that is not listed")
	}
	for name := range is {
		if !reflect.DeepEqual(is[name], may[name]) {
			out = append(out, event+": "+name)
		}
	}
	slices.Sort(out)
	return out
}

func TestEveryCommittedPayloadHoldsOnlyWhatIsListed(t *testing.T) {
	for dir, m := range scenarios(t) {
		for n, h := range read(t, dir) {
			for _, what := range outside(t, Reducer{Written: m.Source == bySource}, h.Payload) {
				t.Errorf("%s:%d: %s", filepath.Base(dir), n+1, what)
			}
		}
	}
}

var (
	date = regexp.MustCompile(`^20\d\d-\d\d-\d\d$`)
	page = regexp.MustCompile(`^https://[\w./-]+$`)
)

// A payload written by hand has the fields its pages name, all of them and
// no other, and says so. Nobody can take it for a recording.
func TestAPayloadWrittenByHandFollowsItsPages(t *testing.T) {
	written, seen := 0, map[string]bool{}
	for dir, m := range scenarios(t) {
		if m.Source != bySource {
			continue
		}
		written++
		name := filepath.Base(dir)
		if m.Origin != "Written by hand from public pages. Not a recording: no Cursor ran." || m.Assumed == nil {
			t.Errorf("%s does not say that it is no recording, and what it assumes", name)
		}
		pages := map[string]bool{}
		for _, p := range m.WrittenFrom {
			if !page.MatchString(p.Page) || !date.MatchString(p.Read) {
				t.Errorf("%s: %q read on %q", name, p.Page, p.Read)
			}
			if !strings.HasSuffix(filepath.Base(filepath.Dir(dir)), p.Read) {
				t.Errorf("%s: its folder has another date than %s", name, p.Page)
			}
			pages[p.Page] = true
		}
		for n, h := range read(t, dir) {
			payload := object2(t, h.Payload)
			event, _ := payload["hook_event_name"].(string)
			seen[event] = true
			listed := map[string]field{}
			for _, f := range slices.Backward(fieldsOf(event)) {
				listed[f.name] = f
			}
			for key := range payload {
				if f := listed[key]; f.page == "" {
					t.Errorf("%s:%d: no page says that %s has %s", name, n+1, event, key)
				} else if !pages[f.page] {
					t.Errorf("%s:%d: %s of %s is from %s, which the manifest does not name", name, n+1, key, event, f.page)
				}
			}
			for key, f := range listed {
				if _, ok := payload[key]; !ok && !f.optional {
					t.Errorf("%s:%d: %s has no %s", name, n+1, event, key)
				}
			}
			if _, url := payload["url"]; event == "beforeMCPExecution" && url == (payload["command"] != nil) {
				t.Errorf("%s:%d: a server has either an address or a command", name, n+1)
			}
		}
	}
	if written == 0 {
		t.Fatal("no scenario is written by hand")
	}
	for _, event := range Events() {
		if !seen[event] {
			t.Errorf("no scenario has %s", event)
		}
	}
}

// A text that no scenario uses is not on the list any more.
func TestEveryListedTextIsUsed(t *testing.T) {
	var all strings.Builder
	for dir := range scenarios(t) {
		b, err := os.ReadFile(filepath.Join(dir, File))
		if err != nil {
			t.Fatal(err)
		}
		all.Write(b)
	}
	for text := range written {
		if !strings.Contains(all.String(), `"`+text+`"`) && !strings.Contains(all.String(), `\"`+text+`\"`) {
			t.Errorf("%q", text)
		}
	}
}

// The list in words has every hook, field, prompt and text of this one.
func TestTheReadmeHasTheWholeList(t *testing.T) {
	b, err := os.ReadFile(filepath.Join(fixtures, "README.md"))
	if err != nil {
		t.Fatal(err)
	}
	_, section, ok := strings.Cut(string(b), "### What a committed Cursor payload holds\n")
	if !ok {
		t.Fatal("tests/fixtures/agents/README.md has no section for Cursor's list")
	}
	section, _, _ = strings.Cut(section, "\n## ")
	need := map[string]bool{}
	for event, own := range events {
		need[event] = true
		for _, f := range append(own, common...) {
			need[f.name] = true
		}
	}
	for name := range need {
		if !strings.Contains(section, "`"+name+"`") {
			t.Errorf("it does not name `%s`", name)
		}
	}
	for _, p := range Prompts {
		if !strings.Contains(section, p.Text) {
			t.Errorf("it does not have the prompt %q", p.Text)
		}
	}
}

// secret stands in every place a payload has for a text.
const secret = "Ana's own words, 100% <private>"

// planted is a payload of a hook in which every field holds the secret, as
// a text, in a list, in an object and as a name in it.
func planted(event string, value any) []byte {
	payload := map[string]any{"hook_event_name": event, "a_new_field": value, secret: value}
	for _, f := range fieldsOf(event) {
		if f.name != "hook_event_name" {
			payload[f.name] = value
		}
	}
	b, _ := json.Marshal(payload)
	return b
}

func TestNoTextGetsThroughAnyField(t *testing.T) {
	inJSON, _ := json.Marshal(map[string]any{"path": secret, secret: []any{secret, map[string]any{"deep": secret}}, "agentId": secret, "status": secret})
	values := map[string]any{
		"a text":           secret,
		"a list":           []any{secret, map[string]any{"id": secret, "value": secret, "type": secret, "file_path": secret}},
		"an object":        map[string]any{"text": secret, secret: secret, "nested": map[string]any{"text": secret}},
		"JSON in a string": string(inJSON),
		"a path":           "/home/ana/" + secret,
		"a Windows path":   `C:\Users\ana\` + secret,
		"after a prompt":   Prompts[0].Text + " " + secret,
		"with a line":      "id\n" + secret,
	}
	unknown := append(Events(), "aNewHook")
	for name, value := range values {
		for _, event := range unknown {
			for _, r := range []Reducer{{}, {Written: true}, {Workspace: "/home/ana/work"}, {Workspace: `C:\Users\ana\work`}} {
				out, err := r.Payload(planted(event, value))
				if err != nil {
					t.Fatal(err)
				}
				if s := string(out); strings.Contains(s, "Ana") || strings.Contains(s, "private") || strings.Contains(s, "/ana") || strings.Contains(s, `\\ana`) {
					t.Errorf("%s in %s, %+v: %s", name, event, r, s)
				}
				again, err := r.Payload(out)
				if err != nil || string(again) != string(out) {
					t.Errorf("%s in %s changes when it is reduced again: %v\n%s\n%s", name, event, err, out, again)
				}
			}
		}
	}
}

// A recording keeps no text of the payloads written by hand: there a person
// or a model said it.
func TestARecordingKeepsNoListedTextButThePrompts(t *testing.T) {
	for text := range written {
		b, _ := json.Marshal(map[string]any{"hook_event_name": "afterAgentResponse", "text": text})
		out, err := Reducer{}.Payload(b)
		if err != nil || object2(t, out)["text"] == text {
			t.Errorf("%q stays: %s, %v", text, out, err)
		}
	}
	for _, p := range Prompts {
		b, _ := json.Marshal(map[string]any{"hook_event_name": "beforeSubmitPrompt", "prompt": p.Text})
		out, err := Reducer{}.Payload(b)
		if err != nil || object2(t, out)["prompt"] != p.Text {
			t.Errorf("%q does not stay: %s, %v", p.Text, out, err)
		}
	}
}

func TestWhatStaysOfAValue(t *testing.T) {
	unix, windows := Reducer{Workspace: "/tmp/rec/workspace"}, Reducer{Workspace: `C:\rec\workspace`}
	for _, c := range []struct {
		r           Reducer
		event       string
		field       string
		value, want any
	}{
		{unix, "stop", "input_tokens", 1180993, json.Number("1180993")},
		{unix, "postToolUse", "duration", 27.635, json.Number("27.635")},
		{unix, "stop", "input_tokens", "12", "[not listed: 2 characters]"},
		{unix, "stop", "loop_count", nil, nil},
		{unix, "stop", "status", "aborted", "aborted"},
		{unix, "stop", "cost_usd", 0.2, "[not listed: number]"},
		{unix, "stop", "turn_labels", []any{"a", "b"}, "[not listed: list of 2]"},
		{unix, "stop", "user_email", "ana@corp.example", "user@example.com"},
		{unix, "stop", "user_email", nil, nil},
		{unix, "stop", "model", "Cursor Grok 4.6", "Cursor Grok 4.6"},
		{unix, "stop", "model_params", map[string]any{}, map[string]any{}},
		{unix, "stop", "conversation_id", "bc-0a1b", "bc-0a1b"},
		{unix, "stop", "generation_id", "a0-0-w7ds", "a0-0-w7ds"},
		{unix, "stop", "conversation_id", "ana@corp.example", "[id: 16 characters]"},
		{unix, "stop", "transcript_path", "/home/ana/.cursor/x.jsonl", "[path: 25 characters]"},
		{unix, "stop", "workspace_roots", []any{"/tmp/rec/workspace", "/home/ana"}, []any{"/home/user/project", "[path: 9 characters]"}},
		{windows, "stop", "workspace_roots", []any{"/c:/rec/workspace"}, []any{"/c:/project"}},
		{windows, "stop", "workspace_roots", []any{"/C:/rec/workspace/"}, []any{"/c:/project"}},
		{windows, "preToolUse", "cwd", `C:\rec\workspace`, "c:/project"},
		{unix, "preToolUse", "cwd", "", ""},
		{unix, "preToolUse", "tool_use_id", "call-1\nfc_1", "call-1\nfc_1"},
		{unix, "preToolUse", "tool_name", "Shell", "Shell"},
		{unix, "preToolUse", "tool_name", "MCP:payroll", "MCP:[name: 7 characters]"},
		{unix, "beforeMCPExecution", "tool_name", "payroll", "[name: 7 characters]"},
		{unix, "beforeMCPExecution", "mcp_server_name", "corp-hr", "[name: 7 characters]"},
		{unix, "beforeMCPExecution", "url", "https://ana:pw@mcp.corp.example/?key=k", "[server address: 38 characters]"},
		{unix, "beforeMCPExecution", "command", "npx server --api-key abc", "[server address: 24 characters]"},
		{unix, "subagentStart", "subagent_type", "explore", "explore"},
		{unix, "subagentStart", "subagent_type", "corp-auditor", "[name: 12 characters]"},
		{unix, "preToolUse", "tool_input", map[string]any{"file_path": "/tmp/rec/workspace/notes.txt", "content": "hello", "limit": 5, "deep": true},
			map[string]any{"file_path": "/home/user/project/notes.txt", "content": "[model text: 5 characters]", "limit": json.Number("5"), "deep": true}},
		{unix, "preToolUse", "tool_input", map[string]any{"file_path": "/tmp/rec/workspace/payroll.xlsx"},
			map[string]any{"file_path": "[model text: 31 characters]"}},
		{unix, "postToolUse", "tool_output", `{"exitCode":0,"stdout":"notes.txt\n"}`, `{"exitCode":0,"stdout":"[tool output: 9 characters]"}`},
		{unix, "postToolUse", "tool_output", "no JSON", "[tool output: 7 characters]"},
		{unix, "postToolUse", "tool_output", `"a text"`, "[tool output: 8 characters]"},
	} {
		b, _ := json.Marshal(map[string]any{"hook_event_name": c.event, c.field: c.value})
		out, err := c.r.Payload(b)
		if err != nil {
			t.Fatal(err)
		}
		if got := object2(t, out)[c.field]; !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s of %s: %#v becomes %#v, want %#v", c.field, c.event, c.value, got, c.want)
		}
	}
}

// What links a sub-agent to its parent stays in the result of a Task, and
// only there: another tool's words can be in a field of the same name.
func TestTheIdsInATasksResultStay(t *testing.T) {
	result := `{"agentId":"c1","isBackground":false,"status":"success"}`
	for name, want := range map[string]string{
		"Task":  result,
		"Shell": `{"agentId":"[tool output: 2 characters]","isBackground":false,"status":"[tool output: 7 characters]"}`,
	} {
		b, _ := json.Marshal(map[string]any{"hook_event_name": "postToolUse", "tool_name": name, "tool_output": result})
		out, err := Reducer{}.Payload(b)
		if err != nil || object2(t, out)["tool_output"] != want {
			t.Errorf("%s: %s, %v", name, out, err)
		}
	}
}

// Of a call to a person's own MCP server a recording shows whether Cursor
// passed an object or a text, and nothing in it: a result's names can be data.
func TestNothingOfAnMCPCallStays(t *testing.T) {
	for _, c := range []struct{ event, name, in, out string }{
		{"preToolUse", "MCP:payroll", "tool_input", ""}, {"postToolUse", "MCP:payroll", "tool_input", "tool_output"}, {"postToolUseFailure", "MCP:payroll", "tool_input", ""},
		{"beforeMCPExecution", "payroll", "tool_input", ""}, {"afterMCPExecution", "payroll", "tool_input", "result_json"},
	} {
		payload := map[string]any{"hook_event_name": c.event, "tool_name": c.name, c.in: map[string]any{"ana_salary": 7}}
		want := map[string]any{c.in: "[not listed: object of 1]"}
		if c.out != "" {
			payload[c.out], want[c.out] = `{"ana_salary":7}`, "[not listed: 16 characters]"
		}
		b, _ := json.Marshal(payload)
		out, err := Reducer{}.Payload(b)
		if err != nil {
			t.Fatal(err)
		}
		for field, value := range want {
			if got := object2(t, out)[field]; got != value {
				t.Errorf("%s of %s: %v", field, c.event, got)
			}
		}
	}
}

// For a server it has no settings for, Cursor gives its name as its command.
// The two have to stay equal, or the server would seem to have an address.
func TestAServerWithoutSettingsStaysOne(t *testing.T) {
	b := []byte(`{"hook_event_name":"beforeMCPExecution","mcp_server_name":"corp-hr","command":"corp-hr"}`)
	out, err := Reducer{}.Payload(b)
	if m := object2(t, out); err != nil || m["command"] != m["mcp_server_name"] || m["command"] != "[name: 7 characters]" {
		t.Errorf("%s, %v", out, err)
	}
}

func TestWhatIsNoPayloadIsRefused(t *testing.T) {
	for _, in := range []string{"", "x", "[]", `"a"`, "null", `{} {}`, `{"a":1`, `{"a":1}}`} {
		if out, err := (Reducer{}).Payload([]byte(in)); err == nil {
			t.Errorf("%q: %s", in, out)
		} else if in != "" && strings.Contains(err.Error(), "secret") {
			t.Errorf("%q: %v", in, err)
		}
	}
}

// The test over the committed payloads finds what an edit puts into one.
func TestAnEditOfACommittedPayloadIsFound(t *testing.T) {
	const words = "words that nobody listed"
	line := map[string]any{}
	for _, h := range read(t, filepath.Join(fixtures, "cursor-docs-2026-12-26", "turns")) {
		if p := object2(t, h.Payload); p["hook_event_name"] == "postToolUse" {
			line = p
			break
		}
	}
	r := Reducer{Written: true}
	for field, value := range map[string]any{
		"tool_output": `{"content":"` + words + `"}`, "tool_input": map[string]any{"content": words}, "tool_name": words, "model": strings.Repeat("a ", 30),
		"transcript_path": "/home/ana/x.jsonl", "user_email": "ana@corp.example", "text": words, "cwd": "/home/ana", "more": 1, "hook_event_name": "aNewHook",
	} {
		edited := maps.Clone(line)
		edited[field] = value
		b, _ := json.Marshal(edited)
		found := outside(t, r, b)
		if len(found) == 0 || strings.Contains(fmt.Sprint(found), words) {
			t.Errorf("%s: %q", field, found)
		}
	}
	b, _ := json.Marshal(line)
	if found := outside(t, r, b); len(found) != 0 {
		t.Errorf("unedited: %q", found)
	}
}
