package hookplayer

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/connect/cursorpayload"
)

// Cursor plays Cursor's desktop app and cursor-agent. Its rules are those of
// the documentation of the hooks (https://docs.grok.com/build/agents-window/hooks),
// and where a comment names another public page, that page's.
type Cursor struct {
	// HooksFile is the user's hooks.json. Its hooks run in its folder.
	HooksFile string
	Transport Transport
	// Env is the environment of the hooks, nil for that of this process.
	// Cursor's own variables are added to it.
	Env []string
}

// CursorSteps reads a scenario of tests/fixtures/agents/cursor-*.
func CursorSteps(folder string) ([]Step, error) {
	hooks, err := cursorpayload.Read(filepath.Join(folder, cursorpayload.File))
	if err != nil {
		return nil, err
	}
	var steps []Step
	for i, h := range hooks {
		if h.Problem != "" {
			continue // Cursor gave the recorder nothing that can be played
		}
		s := Step{At: time.Duration(h.T) * time.Millisecond, Payload: h.Payload}
		s.Event = s.Field("hook_event_name")
		s.Overlaps = i > 0 && h.T-hooks[i-1].T < overlap.Milliseconds()
		steps = append(steps, s)
	}
	return steps, nil
}

// Every hook of Cursor with the value its matcher is tested against: a
// field of the payload, or a word of its own. "" is one for which the
// documentation gives no value.
var cursorHooks = map[string]struct{ field, value string }{
	"sessionStart": {}, "sessionEnd": {}, "preCompact": {}, "workspaceOpen": {},
	"beforeMCPExecution": {}, "afterMCPExecution": {},
	"preToolUse":           {field: "tool_name"},
	"postToolUse":          {field: "tool_name"},
	"postToolUseFailure":   {field: "tool_name"},
	"subagentStart":        {field: "subagent_type"},
	"subagentStop":         {field: "subagent_type"},
	"beforeShellExecution": {field: "command"},
	"afterShellExecution":  {field: "command"},
	"beforeReadFile":       {value: "Read"},
	"afterFileEdit":        {value: "Write"},
	"beforeTabFileRead":    {value: "TabRead"},
	"afterTabFileEdit":     {value: "TabWrite"},
	"beforeSubmitPrompt":   {value: "UserPromptSubmit"},
	"stop":                 {value: "Stop"},
	"afterAgentResponse":   {value: "AgentResponse"},
	"afterAgentThought":    {value: "AgentThought"},
}

// permissions are the hooks that give a permission: output of theirs that is
// not a valid answer refuses.
var permissions = map[string]bool{
	"preToolUse": true, "beforeMCPExecution": true, "beforeShellExecution": true,
	"beforeReadFile": true, "beforeTabFileRead": true, "subagentStart": true,
}

// gate reports whether Cursor waits for the hook's answer before it goes on.
func gate(event string) bool { return permissions[event] || event == "beforeSubmitPrompt" }

const (
	// defaultTimeout is what an entry without a timeout has, from the hook
	// log in https://forum.cursor.com/t/165492 ("with timeout 60000ms").
	defaultTimeout = 60 * time.Second

	// defaultLoopLimit is after how many follow-up messages of a stop or
	// subagentStop hook an entry without a loop_limit runs no more.
	defaultLoopLimit = 5
)

// entry is one hook of the file.
type entry struct {
	Type       string
	Command    string
	Timeout    float64
	Matcher    string
	FailClosed bool            `json:"failClosed"`
	LoopLimit  json.RawMessage `json:"loop_limit"`
}

// comment: Cursor takes // for the start of a comment also between quotes, so
// a command that holds one breaks the whole file
// (https://github.com/eneskirca/nodeterm/blob/main/docs/cursor-agent.md).
var comment = regexp.MustCompile(`//[^\n]*`)

// entries reads the file. An error is what makes Cursor run no hook of it, or
// a mistake Cursor would pass over without a word.
func (c Cursor) entries() (map[string][]entry, error) {
	b, err := os.ReadFile(c.HooksFile)
	if err != nil {
		return nil, err
	}
	var file struct {
		Version json.Number
		Hooks   map[string][]entry
	}
	if err := json.Unmarshal(comment.ReplaceAll(b, nil), &file); err != nil {
		return nil, fmt.Errorf("cursor cannot read %s: %w", c.HooksFile, err)
	}
	if file.Version != "1" {
		return nil, fmt.Errorf("%s has version %q, not 1", c.HooksFile, file.Version)
	}
	for event := range file.Hooks {
		if _, ok := cursorHooks[event]; !ok {
			return nil, fmt.Errorf("cursor has no hook %q", event)
		}
	}
	return file.Hooks, nil
}

// runs reports whether the entry runs for a step.
func (e entry) runs(s Step) (bool, error) {
	if e.Type == "prompt" {
		return false, nil // a model answers it
	}
	if e.Matcher != "" && e.Matcher != "*" {
		on := cursorHooks[s.Event]
		if on.field == "" && on.value == "" {
			return false, fmt.Errorf("nothing says what a matcher of %s is tested against", s.Event)
		}
		if on.field != "" {
			on.value = s.Field(on.field)
		}
		re, err := regexp.Compile(e.Matcher)
		if err != nil {
			return false, err
		}
		if !re.MatchString(on.value) {
			return false, nil
		}
	}
	if s.Event != "stop" && s.Event != "subagentStop" || string(e.LoopLimit) == "null" {
		return true, nil
	}
	limit := defaultLoopLimit
	if len(e.LoopLimit) > 0 {
		if err := json.Unmarshal(e.LoopLimit, &limit); err != nil {
			return false, fmt.Errorf("the loop_limit of %s: %w", s.Event, err)
		}
	}
	var payload struct {
		LoopCount int `json:"loop_count"`
	}
	_ = json.Unmarshal(s.Payload, &payload)
	return payload.LoopCount < limit, nil
}

// play is one run of a scenario.
type play struct {
	Cursor
	entries map[string][]entry
	// taskOf is what tasks returns. before is each tool call's preToolUse,
	// and mcp the last MCP call of a conversation.
	taskOf map[string]string
	before map[string]Step
	mcp    map[string]string
	// turns and tools are the ones that never ran: refused, or part of
	// something that was.
	turns, tools map[string]bool

	mu  sync.Mutex
	err error
}

// Play runs the hooks of a scenario and returns what became of each step, in
// the scenario's order. It waits for every hook it started.
func (c Cursor) Play(ctx context.Context, steps []Step) ([]Outcome, error) {
	entries, err := c.entries()
	if err != nil {
		return nil, err
	}
	p := &play{Cursor: c, entries: entries, taskOf: tasks(steps), before: map[string]Step{}, mcp: map[string]string{}, turns: map[string]bool{}, tools: map[string]bool{}}
	var outcomes []*Outcome
	var running sync.WaitGroup
	for i, s := range steps {
		if s.Overlaps && i > 0 {
			pause(ctx, s.At-steps[i-1].At)
		} else {
			running.Wait()
		}
		o := &Outcome{Step: s}
		outcomes = append(outcomes, o)
		if o.Skipped = !p.reached(s); o.Skipped {
			continue
		}
		if !gate(s.Event) {
			running.Go(func() { p.hooks(ctx, o) })
			continue
		}
		p.hooks(ctx, o)
		if added := p.refusal(o); added != nil {
			outcomes = append(outcomes, added)
			p.hooks(ctx, added)
		}
	}
	running.Wait()
	out := make([]Outcome, len(outcomes))
	for i, o := range outcomes {
		out[i] = *o
	}
	return out, errors.Join(p.err, ctx.Err())
}

func (p *play) fail(err error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.err == nil {
		p.err = err
	}
}

// tasks finds the Task call behind what no prompt starts. Behind a sub-agent,
// by its conversation, it is the one its subagentStart names, else the last
// one before the sub-agent's first hook. Behind a turn its parent has because
// a sub-agent in the background is done, by its generation_id, it is that
// sub-agent's: the one that did something last.
func tasks(steps []Step) map[string]string {
	of, chats := map[string]string{}, map[string]bool{}
	task := ""
	var turns []string
	// parent is the conversation of each Task in the background, and done
	// the last of them to do something in each conversation.
	parent, done := map[string]string{}, map[string]string{}
	for _, s := range steps {
		chat, turn := s.Field("conversation_id"), s.Field("generation_id")
		if !slices.ContainsFunc(turns, func(t string) bool { return partOf(turn, t) }) {
			turns = append(turns, turn)
			if s.Event != "beforeSubmitPrompt" && s.Event != "sessionEnd" && done[chat] != "" {
				of[turn] = done[chat]
			}
		}
		if s.Event == "subagentStart" {
			of[s.Field("subagent_id")] = s.Field("tool_call_id")
		}
		if s.Event == "sessionStart" || s.Event == "beforeSubmitPrompt" || task == "" {
			chats[chat] = true
		} else if !chats[chat] && of[chat] == "" {
			of[chat] = task
		}
		if s.Field("tool_name") == "Task" {
			switch use := s.Field("tool_use_id"); {
			case s.Event == "preToolUse":
				task = use
			case s.Event == "postToolUse" && inBackground(s):
				parent[use], done[chat] = chat, use
			}
		}
		if from, ok := parent[of[chat]]; ok {
			done[from] = of[chat]
		}
	}
	return of
}

// inBackground reports whether a Task's result says that its sub-agent works
// on after it.
func inBackground(s Step) bool {
	var result struct {
		IsBackground bool `json:"isBackground"`
	}
	_ = json.Unmarshal([]byte(s.Field("tool_output")), &result)
	return result.IsBackground
}

// partOf reports whether a generation_id is of a turn: a thought's is its
// turn's with something behind it.
func partOf(generation, turn string) bool {
	return generation == turn || strings.HasPrefix(generation, turn+"-")
}

// reached reports whether the agent gets to a step after the refusals so far.
// A tool call it does not get to never ran either, nor what the sub-agent of
// such a Task does.
func (p *play) reached(s Step) bool {
	use, conversation, turn := toolUse(s), s.Field("conversation_id"), s.Field("generation_id")
	switch s.Event {
	case "beforeMCPExecution":
		p.mcp[conversation] = use
	case "afterMCPExecution": // the documentation gives it no tool_use_id
		if use == "" {
			use = p.mcp[conversation]
		}
	}
	never := func(task string) bool { return task != "" && p.tools[task] }
	if never(p.taskOf[turn]) {
		p.turns[turn] = true
	}
	over := never(use) || never(p.taskOf[conversation]) || never(p.taskOf[s.Field("subagent_id")])
	for t := range p.turns {
		over = over || partOf(turn, t)
	}
	if over && use != "" {
		p.tools[use] = true
	}
	if !over && s.Event == "preToolUse" {
		p.before[use] = s
	}
	return !over
}

func toolUse(s Step) string {
	if use := s.Field("tool_use_id"); use != "" {
		return use
	}
	return s.Field("tool_call_id")
}

// refusal notes what a refused step ends, and returns the hook that Cursor
// runs for a refused tool.
func (p *play) refusal(o *Outcome) *Outcome {
	if !o.Refused {
		return nil
	}
	if o.Event == "beforeSubmitPrompt" {
		p.turns[o.Field("generation_id")] = true
		return nil
	}
	use := toolUse(o.Step)
	call, ok := p.before[use]
	if !ok {
		p.fail(fmt.Errorf("the scenario has a refused %s and no preToolUse for %q", o.Event, use))
		return nil
	}
	p.tools[use] = true
	var payload map[string]any
	if err := json.Unmarshal(call.Payload, &payload); err != nil {
		p.fail(err)
		return nil
	}
	delete(payload, "agent_message")
	payload["hook_event_name"], payload["failure_type"] = "postToolUseFailure", "permission_denied"
	payload["duration"], payload["is_interrupt"] = 0, false
	// The words cursor-agent uses, from the notes on its hooks in
	// https://github.com/judell/bram (docs/agent-specimens/cursor).
	if payload["error_message"] = o.Message; o.Message == "" {
		payload["error_message"] = call.Field("tool_name") + " blocked by " + o.Event + " hook"
	}
	b, err := json.Marshal(payload)
	if err != nil {
		p.fail(err)
		return nil
	}
	return &Outcome{Step: Step{At: o.At, Event: "postToolUseFailure", Payload: b}, Added: true}
}

// hooks runs every entry for a step, one after the other, and merges what
// they answer: a refusal wins over a question, and messages are joined.
func (p *play) hooks(ctx context.Context, o *Outcome) {
	var refused, asked bool
	var message, agentMessage []string
	for _, e := range p.entries[o.Event] {
		runs, err := e.runs(o.Step)
		if err != nil {
			p.fail(err)
			return
		}
		if !runs {
			continue
		}
		r, err := p.run(ctx, e, o.Step)
		if err != nil {
			p.fail(fmt.Errorf("%s: %w", o.Event, err))
			return
		}
		o.Runs = append(o.Runs, r)
		a, v := decide(o.Step, e, r)
		refused, asked = refused || v == refuses, asked || v == asks
		if a.UserMessage != "" {
			message = append(message, a.UserMessage)
		}
		if a.AgentMessage != "" {
			agentMessage = append(agentMessage, a.AgentMessage)
		}
		// The documentation asks a subagentStop for that status, not a stop.
		if a.FollowUp != "" && (o.Event == "stop" || o.Event == "subagentStop" && o.Field("status") == "completed") {
			o.FollowUp = a.FollowUp
		}
	}
	o.Refused, o.Asked = refused || asked, asked && !refused
	// cursor-agent asks nobody: it refuses the call with a sentence of its
	// own, and what the hook wanted to say is lost.
	if !o.Asked {
		o.Message, o.AgentMessage = strings.Join(message, "\n"), strings.Join(agentMessage, "\n")
	}
}

// answer is what a hook prints.
type answer struct {
	Permission   *string
	Continue     *bool
	UserMessage  string         `json:"user_message"`
	AgentMessage string         `json:"agent_message"`
	FollowUp     string         `json:"followup_message"`
	UpdatedInput map[string]any `json:"updated_input"`
}

type verdict int

const (
	passes verdict = iota
	asks
	refuses
)

// decide is what Cursor makes of one command's end.
func decide(s Step, e entry, r Run) (answer, verdict) {
	refusedIf := func(yes bool) verdict {
		if yes {
			return refuses
		}
		return passes
	}
	out := strings.TrimSpace(r.Stdout)
	if r.Status == 2 && !r.TimedOut {
		return answer{}, refusedIf(gate(s.Event))
	}
	if r.Status != 0 || r.TimedOut || out == "" {
		return answer{}, refusedIf(gate(s.Event) && e.FailClosed)
	}
	var a answer
	if err := json.Unmarshal([]byte(out), &a); err != nil || out[0] != '{' {
		return answer{}, refusedIf(permissions[s.Event])
	}
	if s.Event == "beforeSubmitPrompt" {
		return a, refusedIf(a.Continue != nil && !*a.Continue)
	}
	if !permissions[s.Event] || a.Permission == nil {
		return a, passes
	}
	switch *a.Permission {
	case "allow":
		return a, passes
	case "ask":
		switch s.Event {
		case "preToolUse": // taken, and nothing is done with it
			return a, passes
		case "beforeMCPExecution", "beforeShellExecution":
			return a, asks
		}
	}
	return a, refuses
}

// run runs one command.
func (p *play) run(ctx context.Context, e entry, s Step) (Run, error) {
	limit := defaultTimeout
	if e.Timeout > 0 {
		limit = time.Duration(e.Timeout * float64(time.Second))
	}
	ctx, cancel := context.WithTimeout(ctx, limit)
	defer cancel()
	scratch, err := os.MkdirTemp("", "hookplayer-")
	if err != nil {
		return Run{}, err
	}
	defer func() { _ = os.RemoveAll(scratch) }()
	cmd, err := p.Transport.command(ctx, e.Command, s.Payload, scratch)
	if err != nil {
		return Run{}, err
	}
	env := p.Env
	if env == nil {
		env = os.Environ()
	}
	cmd.Dir, cmd.Env = filepath.Dir(p.HooksFile), append(env[:len(env):len(env)], variables(s)...)
	r, err := run(ctx, cmd)
	r.Command = e.Command
	return r, err
}

// variables are the ones Cursor sets for a hook.
func variables(s Step) []string {
	var payload struct {
		Roots []string `json:"workspace_roots"`
	}
	_ = json.Unmarshal(s.Payload, &payload)
	project := ""
	if len(payload.Roots) > 0 {
		project = payload.Roots[0]
	}
	set := []string{"CURSOR_PROJECT_DIR=" + project, "CLAUDE_PROJECT_DIR=" + project, "CURSOR_VERSION=" + s.Field("cursor_version")}
	if email := s.Field("user_email"); email != "" {
		set = append(set, "CURSOR_USER_EMAIL="+email)
	}
	if transcript := s.Field("transcript_path"); transcript != "" {
		set = append(set, "CURSOR_TRANSCRIPT_PATH="+transcript)
	}
	return set
}

// GitBash is Cursor on Windows when it was started from a Git Bash window:
// its text for PowerShell goes to bash, which cannot read it and exits with
// 2 before any command runs
// (https://github.com/stablyai/orca/issues/50797). Any bash does the same,
// so the transport is there on every system.
func GitBash() (Transport, error) {
	bash, err := gitBash()
	about := func(ctx context.Context) *exec.Cmd { return exec.CommandContext(ctx, bash, "--version") }
	return Transport{Name: "Git Bash", about: about, command: func(ctx context.Context, line string, payload []byte, scratch string) (*exec.Cmd, error) {
		file, err := payloadFile(scratch, payload)
		if err != nil {
			return nil, err
		}
		return exec.CommandContext(ctx, bash, "-c", inPowerShell(withoutMark, file, line)), nil
	}}, err
}

// The two encodings a payload was seen to be passed on with. PowerShell puts
// a byte-order mark before what it writes in the second one.
const (
	withoutMark = "[System.Text.UTF8Encoding]::new($false)"
	withMark    = "[System.Text.Encoding]::UTF8"
)

// inPowerShell is a text for PowerShell that pipes the payload in file into
// a hook's command, which the documentation says the desktop app does.
func inPowerShell(encoding, file, line string) string {
	return "$OutputEncoding = " + encoding + "; Get-Content -LiteralPath '" + strings.ReplaceAll(file, "'", "''") +
		"' -Raw -Encoding UTF8 | & { $input | " + line + " }" + passStatus
}

// passStatus ends a text for PowerShell with the exit status of the command
// in it, which PowerShell itself would turn into 0 or 1.
const passStatus = "; if ($LASTEXITCODE) { exit $LASTEXITCODE }"

func payloadFile(folder string, payload []byte) (string, error) {
	file := filepath.Join(folder, "payload.json")
	return file, os.WriteFile(file, bytes.TrimSpace(payload), 0o600)
}
