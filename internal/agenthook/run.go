// Package agenthook runs the hooks that `flightdeck connect` installs in a
// coding agent: `flightdeck agent-hook <agent> [<event>] --config <file>`.
// It holds what is the same for every agent: ending in time and with exit
// status 0, the one answer on stdout, sending events, keeping those that
// could not be sent, and the state between hooks. An agent's own package
// adds a Handle that reads its payloads. ARCHITECTURE.md (Coding agents >
// The hook command) states the rules.
package agenthook

import (
	"context"
	"encoding/json"
	"io"
	"log"
	"os/signal"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
)

const (
	// Subcommand is the subcommand of the flightdeck binary a hook runs. It
	// is not in the help. ConfigFlag names the agent's saved file.
	Subcommand = "agent-hook"
	ConfigFlag = "--config"
)

const (
	// GateLimit is how long a hook that can refuse something may take, and
	// what an event has whose agent names no other limit. A person waits
	// for it before each tool call.
	GateLimit = 2500 * time.Millisecond

	// ReportLimit is the limit of a hook that can only report.
	ReportLimit = 5 * time.Second

	// endMargin is how long before the limit a handler's context ends, so
	// that a request it gives up can still be kept: a few file writes,
	// which take milliseconds.
	endMargin = 250 * time.Millisecond

	// writeGrace bounds the wait for an answer being written when the limit
	// is reached. An answer fits a pipe's buffer, so only an agent that
	// stopped reading makes it last.
	writeGrace = 100 * time.Millisecond

	// maxInput bounds the hook's input held in memory. A payload carries at
	// most one tool's input and output, a few megabytes in the worst case.
	maxInput = 32 << 20
)

// Agent is one coding agent's part.
type Agent struct {
	// ID is its connector id, which is also its framework: "gemini-cli".
	ID string
	// OwnTelemetry is true when its content travels in its own telemetry,
	// which no variable of ours reaches (agentfiles.File.ForRun).
	OwnTelemetry bool
	// NoDecision is its answer that decides nothing, "" for no output.
	NoDecision string
	// Limit is how long the hook of an event may take. Nil or 0 is
	// GateLimit.
	Limit func(event string) time.Duration
	// Reports says whether an event's hook can only report, so that nobody
	// waits for its answer. Any other is a gate, which sends its own event
	// before the kept ones (Run.Post). Nil is none.
	Reports func(event string) bool
	// Words is what the events of a directive say about this agent. It gets
	// the directive because a degrade can end in two ways. Nil is an agent
	// no directive acts on.
	Words func(Directive) Words
	// Handle does the hook's work and returns what to print, nil for no
	// decision. It must return when ctx ends.
	Handle func(ctx context.Context, r *Run) []byte
}

// IO is what a hook uses of the process.
type IO struct {
	Agents  []Agent
	Version string
	Getenv  func(string) string
	Stdin   io.Reader
	Stdout  io.Writer
	// Exit ends the process when the limit is reached.
	Exit func(status int)
}

// Run is one hook's run, as its agent's Handle sees it.
type Run struct {
	// Event is the hook's event and Input its payload, in UTF-8 without a
	// byte-order mark (Text).
	Event string
	Input []byte
	// File is what connect saved, narrowed by the variables of this run.
	File agentfiles.File

	agent   Agent
	version string
	base    string // the server's base URL
	state   state
	client  client
	// met holds the keys of the sessions this is the first hook of.
	met map[string]bool
	// fresh is true in the first hook of a new session, which tries to send
	// during a pause; down is true once a request of this run got no answer.
	fresh, down bool
	// reports is Agent.Reports of the event. gateSpent is what a gate spent
	// on kept events, of gateOwed.
	reports   bool
	gateSpent time.Duration
	// passed holds the names of kept events that cannot be read or deleted,
	// held those of them that are done with and only wait to be deleted.
	passed map[string]bool
	held   []string
	// longest is the longest a request of this run took to be answered.
	longest time.Duration
}

// Main runs one hook. args is the command line after the subcommand. The
// caller exits with status 0 when it returns, whatever happened.
func Main(args []string, sys IO) {
	start := time.Now()
	c, ok := parse(args)
	var agent Agent
	for _, a := range sys.Agents {
		if a.ID == c.agent {
			agent = a
		}
	}
	out := answer{w: sys.Stdout, none: agent.NoDecision, done: make(chan struct{})}
	timer := time.AfterFunc(GateLimit, func() {
		go out.give(nil)
		select {
		case <-out.done:
		case <-time.After(writeGrace):
		}
		sys.Exit(0)
	})
	defer timer.Stop()
	defer func() {
		if recover() != nil {
			out.give(nil)
		}
	}()
	// Libraries log to stderr, which an agent may show or read as a
	// refusal, and a reader that is gone must not end the process with a
	// signal.
	log.SetOutput(io.Discard)
	signal.Ignore(syscall.SIGPIPE)

	// The input is read whatever follows: an agent may take a hook that
	// closes its input early for a failed one.
	input, err := io.ReadAll(io.LimitReader(sys.Stdin, maxInput+1))
	if !ok || err != nil || len(input) > maxInput {
		out.give(nil)
		return
	}
	r := load(c, agent, sys)
	if r == nil {
		out.give(nil)
		return
	}
	r.Input, _ = Text(input)
	if r.Event == "" {
		r.Event = eventOf(r.Input)
	}
	r.reports = agent.Reports != nil && agent.Reports(r.Event)
	limit := GateLimit
	if agent.Limit != nil {
		if l := agent.Limit(r.Event); l > 0 {
			limit = l
		}
	}
	timer.Reset(time.Until(start.Add(limit)))
	ctx, cancel := context.WithDeadline(context.Background(), start.Add(limit-endMargin))
	defer cancel()
	out.give(agent.Handle(ctx, r))
	r.state.sweep(ctx)
}

// load returns the run of the hook the command names, nil when there is
// nothing for it to do: no usable saved file, or an agent this binary does
// not know.
func load(c command, agent Agent, sys IO) *Run {
	place, err := agentfiles.Of(c.config)
	if err != nil {
		return nil
	}
	file, err := place.Load()
	if err != nil {
		return nil
	}
	base := agentfiles.ServerBase(file.Server)
	if !strings.HasPrefix(base, "http://") && !strings.HasPrefix(base, "https://") || agent.Handle == nil {
		return nil
	}
	return &Run{
		Event:   c.event,
		File:    file.ForRun(sys.Getenv, agent.OwnTelemetry),
		agent:   agent,
		version: sys.Version,
		base:    base,
		state:   state{dir: place.State},
		client:  newClient(),
	}
}

type command struct{ agent, event, config string }

// parse reads the command line. ok is false when it is not one connect
// installs; the agent is then still the one it names.
func parse(args []string) (c command, ok bool) {
	ok = true
	for i := 0; i < len(args); i++ {
		switch {
		case args[i] == ConfigFlag && i+1 < len(args):
			i++
			c.config = args[i]
		case strings.HasPrefix(args[i], "-"):
			ok = false
		case c.agent == "":
			c.agent = args[i]
		case c.event == "":
			c.event = args[i]
		default:
			ok = false
		}
	}
	return c, ok
}

// eventOf is the event a payload names, "" when it names none.
func eventOf(input []byte) string {
	var p struct {
		Name string `json:"hook_event_name"`
	}
	if json.Unmarshal(input, &p) != nil {
		return ""
	}
	return p.Name
}

// answer is the one write to stdout.
type answer struct {
	w     io.Writer
	none  string
	taken atomic.Bool
	done  chan struct{}
}

// give writes b, or the agent's "no decision" when b is empty. Only the
// first call writes.
func (a *answer) give(b []byte) {
	if !a.taken.CompareAndSwap(false, true) {
		return
	}
	defer close(a.done)
	if len(b) == 0 {
		b = []byte(a.none)
	}
	if len(b) > 0 {
		_, _ = a.w.Write(b)
	}
}
