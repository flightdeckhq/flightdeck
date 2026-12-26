// Package cursorpayload is the list of what a committed payload of Cursor's
// hooks may hold, and the Reducer that leaves nothing else. The recorder
// (cursorpayload/recorder) reduces with it before it writes, and a test
// holds every payload under tests/fixtures/agents/cursor-* to it.
//
// It is a list of what stays: a text nobody listed becomes a placeholder
// with its kind and length, a field nobody listed keeps its name and the
// kind of its value. tests/fixtures/agents/README.md says the same in words.
package cursorpayload

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"
)

// File is the one file of a scenario: a Hook on each line.
const File = "hooks.jsonl"

// maxLine bounds a line of File. A reduced payload is a few kilobytes.
const maxLine = 1 << 20

// Hook is one run of a hook.
type Hook struct {
	// T is when it started, in milliseconds. Only differences count.
	T       int64           `json:"t"`
	Payload json.RawMessage `json:"payload,omitempty"`
	// Mark is true when one or more byte-order marks stood before the payload.
	Mark bool `json:"byte_order_mark,omitempty"`
	// Problem says why there is no payload, in one of the sentences below.
	Problem string `json:"problem,omitempty"`
}

// What Problem can say. None of them quotes the input.
const (
	NoInput  = "the hook got no input"
	TooLarge = "the input is larger than the recorder reads"
	noObject = "the input is no JSON object; it has %d bytes"
)

// NoObject is the Problem of an input of that many bytes. The error of a JSON
// parser would quote it.
func NoObject(size int) string { return fmt.Sprintf(noObject, size) }

// Read returns the hooks of a scenario's File.
func Read(file string) ([]Hook, error) {
	f, err := os.Open(file)
	if err != nil {
		return nil, err
	}
	defer func() { _ = f.Close() }()
	var hooks []Hook
	lines := bufio.NewScanner(f)
	lines.Buffer(nil, maxLine)
	for lines.Scan() {
		var h Hook
		if err := json.Unmarshal(lines.Bytes(), &h); err != nil {
			return nil, fmt.Errorf("%s:%d: %w", file, len(hooks)+1, err)
		}
		hooks = append(hooks, h)
	}
	return hooks, lines.Err()
}

// The public pages that say what Cursor sends.
const (
	// docsPage is the documentation of the hooks.
	docsPage = "https://docs.grok.com/build/agents-window/hooks"
	// tokensPage: the vendor's staff on the four token counts, which docsPage
	// leaves out, and on subagent_id in subagentStop.
	tokensPage = "https://forum.cursor.com/t/168317"
	// sessionPage: a user's list of the fields of stop, confirmed by the
	// vendor's staff. docsPage gives session_id for two hooks only.
	sessionPage = "https://forum.cursor.com/t/165492"
	// mcpPage: an MCP call's hooks share its tool_use_id.
	mcpPage = "https://github.com/rxm7706/local-recipes/blob/main/tests/scripts/fixtures/cursor_hooks/live-payloads-158-7-2026.12.02-8b70b6c-probe.json"
)

// Prompt is one thing the recorder asks a person to do in Cursor.
type Prompt struct {
	Text string
	// Then is what else to do, "" for nothing.
	Then string
}

// Prompts are the recorder's. They stay in a recording: a prompt is the
// first thing a reader reports, and it tells the turns apart.
var Prompts = []Prompt{
	{Text: "Create notes.txt with the word hello, then read it back."},
	{Text: "Use a subagent to list the files here and report what it returned."},
	{Text: "Start a background subagent that counts the files here, and tell me a joke meanwhile."},
	{Text: "Say café"},
	{Text: "Call one tool of one of your MCP servers.", Then: "Its name, its server's name and address, and what goes into it and comes out become placeholders."},
	{Text: "Count slowly to 200", Then: "Press Stop in the middle."},
}

// written are the other texts of the payloads written by hand, which no
// person, model or tool said. A recording keeps none of them.
var written = set(
	// What the agent says and thinks.
	"The file comes first.", "Writing the file.", "notes.txt says hello.", "café", "Running the tests.",
	"One test fails.", "I ask the tool.", "The tool answered hello.", "A subagent can do this.", "There is one file: notes.txt",
	"The subagent is counting. Here is a joke.", "The subagent counted one file.", "I look at the files.", "One, two, three.",
	// The arguments and results of the tools.
	"hello", "npm test", "sleep 30", "rm notes.txt", "ls", "List the files", "List the files here.", "Count the files", "Count the files here.",
	// Why a tool failed.
	"Command failed with exit code 1", "Command timed out after 30s", "Shell blocked by preToolUse hook", "Command was aborted",
	// MCP: the tool, its two servers and how they are reached.
	"echo", "text", "docs", "https://mcp.example.com/mcp", "notes", "npx -y notes-server --root .",
)

// subagentTypes are the ones docsPage names.
var subagentTypes = set("generalPurpose", "explore", "shell")

// files are the names a path inside the workspace may have.
var files = set("notes.txt")

func set(names ...string) map[string]bool {
	m := map[string]bool{}
	for _, n := range names {
		m[n] = true
	}
	return m
}

// field is one field of a payload.
type field struct {
	name string
	keep rule
	// page says that Cursor sends it. "" is a field that is kept if a
	// recording has it and that no payload written by hand may use.
	page string
	// optional is true where the page says so, or shows payloads without it.
	optional bool
}

// Kinds of text, as a placeholder names them.
const (
	prompt    = "prompt"
	modelText = "model text"
	output    = "tool output"
	failure   = "error"
	location  = "path"
	identity  = "id"
	word      = "name"
	address   = "server address"
	unlisted  = "not listed"
)

var (
	// An id: Cursor's are UUIDs, some with a prefix or a suffix, and a tool
	// call's can be two of a provider's with a line break between.
	id = matching(identity, `[\w.:-]{1,80}(\n[\w.:-]{1,80})?`)
	// A state, a version, the name of a built-in tool.
	state = matching(word, `[\w.-]{1,40}`)
	// A model's name, which can have spaces: "Cursor Grok 4.6".
	model = matching(word, `[\w.:/()+\[\]=-]+( [\w.:/()+\[\]=-]+){0,4}`)
	paths = each(aPath)
	// The name of an MCP server or of its tool stays only when it is listed:
	// which ones a person has is theirs.
	named = text(word)
)

// common is what every hook gets.
var common = []field{
	{"conversation_id", id, docsPage, false},
	{"generation_id", id, docsPage, false},
	{"model", model, docsPage, false},
	{"model_id", model, docsPage, true},
	{"model_params", params, docsPage, true},
	{"hook_event_name", state, docsPage, false},
	{"cursor_version", state, docsPage, false},
	{"workspace_roots", paths, docsPage, false},
	{"user_email", email, docsPage, false},
	{"transcript_path", aPath, docsPage, false},
	{"session_id", id, sessionPage, false},
	{"composer_mode", state, "", true},
}

// tokens are the counts of a whole turn.
var tokens = []field{
	{"input_tokens", number, tokensPage, true},
	{"output_tokens", number, tokensPage, true},
	{"cache_read_tokens", number, tokensPage, true},
	{"cache_write_tokens", number, tokensPage, true},
}

// child is what may tie a sub-agent's own hook to its parent.
var child = []field{
	{"parent_conversation_id", id, "", true},
	{"parent_tool_call_id", id, "", true},
	{"agent_id", id, "", true},
	{"agent_type", subagentType, "", true},
}

// events is each hook of the list with the fields it has beside common.
// The hooks around a shell command and a file are not on it: a tool's own
// hooks say the same.
var events = map[string][]field{
	"sessionStart": {
		{"is_background_agent", flag, docsPage, false},
		{"composer_mode", state, docsPage, true},
	},
	// docsPage has no token counts here. They were seen to repeat the last
	// turn's, which a reader must not take for this one's.
	"beforeSubmitPrompt": append([]field{
		{"prompt", text(prompt), docsPage, false},
		{"attachments", each(object(map[string]rule{"type": state, "file_path": aPath})), docsPage, false},
	}, unsaid(tokens)...),
	"preToolUse": append([]field{
		{"tool_name", tool, docsPage, false},
		{"tool_input", data(modelText), docsPage, false},
		{"tool_use_id", id, docsPage, false},
		{"cwd", aPath, docsPage, false},
		{"agent_message", text(modelText), docsPage, true},
	}, child...),
	"beforeMCPExecution": append([]field{
		{"tool_name", named, docsPage, false},
		{"tool_input", data(modelText), docsPage, false},
		{"mcp_server_name", named, docsPage, false},
		{"mcp_server_url", reach, docsPage, true},
		{"url", reach, docsPage, true},
		{"command", reach, docsPage, true},
		{"tool_use_id", id, mcpPage, false},
	}, child...),
	"afterMCPExecution": {
		{"tool_name", named, docsPage, false},
		{"tool_input", data(modelText), docsPage, false},
		{"mcp_server_name", named, docsPage, false},
		{"mcp_server_url", reach, docsPage, true},
		{"result_json", data(output), docsPage, false},
		{"duration", number, docsPage, false},
		{"tool_use_id", id, "", true},
	},
	"postToolUse": append([]field{
		{"tool_name", tool, docsPage, false},
		{"tool_input", data(modelText), docsPage, false},
		{"tool_output", data(output), docsPage, false},
		{"tool_use_id", id, docsPage, false},
		{"cwd", aPath, docsPage, false},
		{"duration", number, docsPage, false},
	}, child...),
	"postToolUseFailure": append([]field{
		{"tool_name", tool, docsPage, false},
		{"tool_input", data(modelText), docsPage, false},
		{"tool_use_id", id, docsPage, false},
		{"cwd", aPath, docsPage, false},
		{"error_message", text(failure), docsPage, false},
		{"failure_type", state, docsPage, false},
		{"duration", number, docsPage, false},
		{"is_interrupt", flag, docsPage, false},
	}, child...),
	"subagentStart": {
		{"subagent_id", id, docsPage, false},
		{"subagent_type", subagentType, docsPage, false},
		{"task", text(modelText), docsPage, false},
		{"parent_conversation_id", id, docsPage, false},
		{"tool_call_id", id, docsPage, false},
		{"subagent_model", model, docsPage, false},
		{"is_parallel_worker", flag, docsPage, false},
		{"git_branch", text(word), docsPage, true},
	},
	"subagentStop": {
		{"subagent_id", id, tokensPage, false},
		{"subagent_type", subagentType, docsPage, false},
		{"status", state, docsPage, false},
		{"task", text(modelText), docsPage, false},
		{"description", text(modelText), docsPage, false},
		{"summary", text(modelText), docsPage, false},
		{"duration_ms", number, docsPage, false},
		{"message_count", number, docsPage, false},
		{"tool_call_count", number, docsPage, false},
		{"loop_count", number, docsPage, false},
		{"modified_files", paths, docsPage, false},
		{"agent_transcript_path", aPath, docsPage, false},
		{"parent_conversation_id", id, "", true},
		{"tool_call_id", id, "", true},
		{"child_conversation_id", id, "", true},
	},
	"afterAgentThought": {
		{"text", text(modelText), docsPage, false},
		{"duration_ms", number, docsPage, true},
	},
	"afterAgentResponse": append([]field{
		{"text", text(modelText), docsPage, false},
	}, tokens...),
	"stop": append([]field{
		{"status", state, docsPage, false},
		{"loop_count", number, docsPage, false},
	}, tokens...),
	"preCompact": {
		{"trigger", state, docsPage, false},
		{"context_usage_percent", number, docsPage, false},
		{"context_tokens", number, docsPage, false},
		{"context_window_size", number, docsPage, false},
		{"message_count", number, docsPage, false},
		{"messages_to_compact", number, docsPage, false},
		{"is_first_compaction", flag, docsPage, false},
	},
	"sessionEnd": {
		{"reason", state, docsPage, false},
		{"duration_ms", number, docsPage, false},
		{"is_background_agent", flag, docsPage, false},
		{"final_status", state, docsPage, false},
		{"error_message", text(failure), docsPage, true},
	},
}

// unsaid is fields on a hook for which no page names them.
func unsaid(fields []field) []field {
	out := slices.Clone(fields)
	for i := range out {
		out[i].page = ""
	}
	return out
}

// Events is every hook of the list, sorted: the ones the recorder asks for.
func Events() []string {
	var names []string
	for name := range events {
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}

// fieldsOf returns the fields of a hook, its own before the common ones.
func fieldsOf(event string) []field { return slices.Concat(events[event], common) }

// Reducer leaves of a payload what the list keeps.
type Reducer struct {
	// Workspace is the folder the recording was made in. A path in it is
	// kept with a stand-in for the folder.
	Workspace string
	// Written is true for a payload written by hand, whose own texts stay.
	Written bool
}

// Payload reduces one payload. What it returned stays the same when it is
// reduced again.
func (r Reducer) Payload(payload []byte) ([]byte, error) {
	v, err := decode(payload)
	if err != nil {
		return nil, err
	}
	fields, ok := v.(map[string]any)
	if !ok {
		return nil, errors.New("the payload is not a JSON object")
	}
	event, _ := fields["hook_event_name"].(string)
	name, _ := fields["tool_name"].(string)
	server, _ := fields["mcp_server_name"].(string)
	now := &reduction{Reducer: r, server: server, task: name == "Task", mcp: strings.HasPrefix(name, "MCP:") || strings.HasSuffix(event, "MCPExecution")}
	rules := map[string]rule{}
	for _, f := range slices.Backward(fieldsOf(event)) {
		rules[f.name] = f.keep // its own over a common one
	}
	return encode(now.members(rules, fields))
}

// reduction is the reducing of one payload.
type reduction struct {
	Reducer
	server string // the payload's mcp_server_name
	task   bool   // the tool is the one that starts a sub-agent
	mcp    bool   // the tool is an MCP server's
}

// rule returns what stays of a field's value, which is not null.
type rule func(r *reduction, v any) any

// members keeps each member of an object by its rule, and of one without a
// rule the name and the kind of its value.
func (r *reduction) members(rules map[string]rule, members map[string]any) map[string]any {
	out := map[string]any{}
	for name, value := range members {
		switch {
		case value == nil && fieldName.MatchString(name):
			out[name] = nil
		case rules[name] != nil:
			out[name] = rules[name](r, value)
		case fieldName.MatchString(name):
			out[name] = kindOf(value)
		}
	}
	return out
}

var (
	// fieldName is a name, not a text used as a key.
	fieldName = regexp.MustCompile(`^[A-Za-z_][\w-]{0,63}$`)

	placeholder = regexp.MustCompile(`^\[(?:(?:` + strings.Join([]string{prompt, modelText, output, failure, location, identity, word, address, unlisted}, "|") +
		`): \d+ characters|` + unlisted + `: (?:number|flag|list of \d+|object of \d+))\]$`)
)

// replace is the placeholder for a text of a kind.
func replace(kind, s string) string {
	s = strings.TrimSpace(s)
	if s == "" || placeholder.MatchString(s) {
		return s
	}
	return fmt.Sprintf("[%s: %d characters]", kind, utf8.RuneCountInString(s))
}

// kindOf is the placeholder for a value of no listed field, or of another
// kind than its field has.
func kindOf(v any) any {
	switch v := v.(type) {
	case string:
		return replace(unlisted, v)
	case json.Number:
		return "[" + unlisted + ": number]"
	case bool:
		return "[" + unlisted + ": flag]"
	case []any:
		return fmt.Sprintf("[%s: list of %d]", unlisted, len(v))
	case map[string]any:
		return fmt.Sprintf("[%s: object of %d]", unlisted, len(v))
	}
	return nil
}

func number(_ *reduction, v any) any {
	if n, ok := v.(json.Number); ok {
		return n
	}
	return kindOf(v)
}

func flag(_ *reduction, v any) any {
	if b, ok := v.(bool); ok {
		return b
	}
	return kindOf(v)
}

// ofText is a rule for a field that holds a text.
func ofText(keep func(r *reduction, s string) string) rule {
	return func(r *reduction, v any) any {
		if s, ok := v.(string); ok {
			return keep(r, s)
		}
		return kindOf(v)
	}
}

// matching keeps a value that has the form of its kind.
func matching(kind, form string) rule {
	whole := regexp.MustCompile(`^(?:` + form + `)$`)
	return ofText(func(_ *reduction, s string) string {
		if whole.MatchString(s) {
			return s
		}
		return replace(kind, s)
	})
}

// text keeps a text that is listed.
func text(kind string) rule {
	return ofText(func(r *reduction, s string) string { return r.listed(kind, s) })
}

func (r *reduction) listed(kind, s string) string {
	bare := strings.TrimSpace(s)
	if r.Written && written[bare] || slices.ContainsFunc(Prompts, func(p Prompt) bool { return p.Text == bare }) {
		return s
	}
	return replace(kind, s)
}

// email is one address for every account.
func email(_ *reduction, _ any) any { return "user@example.com" }

// each applies a rule to every item of a list.
func each(item rule) rule {
	return func(r *reduction, v any) any {
		items, ok := v.([]any)
		if !ok {
			return kindOf(v)
		}
		out := make([]any, len(items))
		for i, it := range items {
			if it != nil {
				out[i] = item(r, it)
			}
		}
		return out
	}
}

// object keeps the members of an object, those it has a rule for by it.
func object(rules map[string]rule) rule {
	return func(r *reduction, v any) any {
		if members, ok := v.(map[string]any); ok {
			return r.members(rules, members)
		}
		return kindOf(v)
	}
}

// params is a list of settings. Cursor was also seen to send an object.
func params(r *reduction, v any) any {
	if members, ok := v.(map[string]any); ok {
		out := map[string]any{}
		for name, value := range members {
			if fieldName.MatchString(name) {
				out[name] = state(r, value)
			}
		}
		return out
	}
	return each(object(map[string]rule{"id": state, "value": state}))(r, v)
}

// tool keeps the name of a built-in tool. An MCP tool is "MCP:<name>".
func tool(r *reduction, v any) any {
	if s, ok := v.(string); ok {
		if name, ok := strings.CutPrefix(s, "MCP:"); ok {
			return "MCP:" + r.listed(word, name)
		}
	}
	return state(r, v)
}

func subagentType(r *reduction, v any) any {
	if s, ok := v.(string); ok && subagentTypes[s] {
		return s
	}
	return named(r, v)
}

// reach is how an MCP server is reached. For a server it has no settings
// for, Cursor repeats the name here, and a reader has to see that.
func reach(r *reduction, v any) any {
	if s, ok := v.(string); ok && s == r.server {
		return named(r, v)
	}
	return text(address)(r, v)
}

// data is what goes into a tool or comes out of it: an object, or JSON in a
// string. Names, numbers and flags stay, and of the texts the listed ones
// and the paths in the workspace. Of a person's own MCP server nothing stays
// but which of the two it was and how many members or characters it had:
// there the names can be data as well.
func data(kind string) rule {
	return func(r *reduction, v any) any {
		if r.mcp && !r.Written {
			return kindOf(v)
		}
		s, ok := v.(string)
		if !ok {
			return r.tree(kind, v)
		}
		inner, err := decode([]byte(s))
		if err != nil {
			return r.listed(kind, s)
		}
		switch inner.(type) {
		case map[string]any, []any:
			if out, err := encode(r.tree(kind, inner)); err == nil {
				return string(out)
			}
		}
		return replace(kind, s)
	}
}

// taskData are the values in a Task's input and output that a reader needs.
var taskData = map[string]rule{"agentId": id, "status": state, "subagent_type": subagentType, "model": model}

func (r *reduction) tree(kind string, v any) any {
	switch v := v.(type) {
	case string:
		if p, ok := r.inside(v); ok {
			return p
		}
		return r.listed(kind, v)
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = r.tree(kind, item)
		}
		return out
	case map[string]any:
		out := map[string]any{}
		for key, item := range v {
			if keep := taskData[key]; keep != nil && r.task && item != nil {
				out[key] = keep(r, item)
				continue
			}
			if !fieldName.MatchString(key) {
				key = replace(kind, key)
			}
			out[key] = r.tree(kind, item)
		}
		return out
	}
	return v
}

// aPath keeps a path in the workspace.
func aPath(r *reduction, v any) any {
	return ofText(func(r *reduction, s string) string {
		if p, ok := r.inside(s); ok {
			return p
		}
		return replace(location, s)
	})(r, v)
}

// The stand-ins for the workspace. Cursor writes a folder on a Windows drive
// with a slash before the drive's letter in some fields and without in
// others, which a reader has to cope with, so each form has its own.
const (
	unixRoot  = "/home/user/project"
	driveRoot = "c:/project"
)

var onDrive = regexp.MustCompile(`^/?[A-Za-z]:/`)

// inside returns a path in the workspace, or the workspace, with the
// stand-in for it. It keeps the names in files and no other.
func (r *reduction) inside(s string) (string, bool) {
	if files[s] {
		return s, true
	}
	p, slash := plain(s)
	root := unixRoot
	if onDrive.MatchString(p) {
		root = driveRoot
	}
	workspace, _ := plain(r.Workspace)
	for _, folder := range []string{workspace, root} {
		if folder == "" {
			continue
		}
		if p == folder {
			return slash + root, true
		}
		if name, ok := strings.CutPrefix(p, folder+"/"); ok && files[name] {
			return slash + root + "/" + name, true
		}
	}
	return "", false
}

// plain is a path with slashes and a small letter for its drive, and the
// slash that stood before the drive.
func plain(s string) (p, slash string) {
	if s == "" {
		return "", ""
	}
	p = path.Clean(strings.ReplaceAll(s, `\`, "/"))
	if !onDrive.MatchString(p) {
		return p, ""
	}
	if p[0] == '/' {
		p, slash = p[1:], "/"
	}
	return strings.ToLower(p[:1]) + p[1:], slash
}

func decode(b []byte) (any, error) {
	d := json.NewDecoder(bytes.NewReader(b))
	d.UseNumber()
	var v any
	if err := d.Decode(&v); err != nil {
		return nil, err
	}
	if _, err := d.Token(); err != io.EOF {
		return nil, errors.New("more than one JSON value")
	}
	return v, nil
}

func encode(v any) ([]byte, error) {
	var b bytes.Buffer
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	if err := e.Encode(v); err != nil {
		return nil, err
	}
	return bytes.TrimRight(b.Bytes(), "\n"), nil
}
