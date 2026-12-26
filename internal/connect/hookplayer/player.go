// Package hookplayer takes the place of a coding agent that runs hooks. It
// reads the hook file a connector wrote as the agent reads it, hands the
// payloads of a scenario to the commands in it as the agent does, and applies
// their answers as the agent would. No program of an agent runs, so a
// connector and its handler can be tested where the agent cannot be.
//
// This file is what every agent needs. Cursor's rules are in cursor.go; the
// rules of another agent are one more file beside it.
package hookplayer

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strings"
	"time"
)

// Step is one hook of a scenario.
type Step struct {
	// At is when the agent starts it.
	At      time.Duration
	Event   string
	Payload json.RawMessage
	// Overlaps is true when the agent starts it without waiting for the
	// step before. One whose answer decides something is always waited for.
	Overlaps bool
}

// overlap is how close together two hooks start that run at the same time.
// Starting a hook's own process takes about as long.
const overlap = 20 * time.Millisecond

// Field returns a text of the payload, "" when it has none of that name.
func (s Step) Field(name string) string {
	var fields map[string]any
	_ = json.Unmarshal(s.Payload, &fields)
	text, _ := fields[name].(string)
	return text
}

// Pair returns steps with two of them, which the agent starts together, in
// the order first, second and gap apart. Both stand where the earlier one
// stood.
func Pair(steps []Step, first, second int, gap time.Duration) []Step {
	a, b := steps[first], steps[second]
	at := min(first, second)
	a.At, a.Overlaps = steps[at].At, steps[at].Overlaps
	b.At, b.Overlaps = a.At+gap, true
	rest := slices.Clone(steps)
	rest = slices.Delete(rest, max(first, second), max(first, second)+1)
	rest = slices.Delete(rest, at, at+1)
	return slices.Insert(rest, at, a, b)
}

// Run is one command that ran for a step.
type Run struct {
	Command        string
	Status         int
	Stdout, Stderr string
	TimedOut       bool
	Start          time.Time
	Took           time.Duration
}

// Outcome is what became of a step.
type Outcome struct {
	Step
	// Runs are the commands that ran for it, in the order of the file.
	Runs []Run
	// Skipped is true when the agent did not get here, because of a refusal
	// before. Added is true for a step the scenario does not have, which a
	// refusal caused.
	Skipped, Added bool
	// Refused is true when the agent does not do what the hook was asked
	// about. Asked is true when that is because a hook wanted a person to be
	// asked.
	Refused, Asked bool
	// Message is what a hook gave for the person to read, AgentMessage what
	// it gave for the model.
	Message, AgentMessage string
	// FollowUp is the prompt a hook wants sent next.
	FollowUp string
}

// Transport is one way an agent runs a hook's command and hands it the
// payload.
type Transport struct {
	Name string
	// LosesAccents is true when a character outside ASCII does not arrive as
	// it was sent.
	LosesAccents bool
	// Marks is how many byte-order marks in UTF-8 arrive before the payload.
	Marks int
	// command builds the process. scratch is an empty folder that is there
	// until it ends.
	command func(ctx context.Context, line string, payload []byte, scratch string) (*exec.Cmd, error)
	// about builds a process that prints what the shell is, on one line.
	about func(ctx context.Context) *exec.Cmd
}

// aboutLimit is for the start of one shell, on a machine that is busy with
// the tests that failed.
const aboutLimit = 30 * time.Second

// About says what a payload's way depends on beside the payload, for the
// message of a test that failed on a machine nobody can look at.
func (t Transport) About() string {
	ctx, cancel := context.WithTimeout(context.Background(), aboutLimit)
	defer cancel()
	out, err := t.about(ctx).CombinedOutput()
	if err != nil {
		out = fmt.Append(out, " ", err)
	}
	return fmt.Sprintf("%s: %s; %s; the temporary folder is %s", t.Name, strings.TrimSpace(string(out)), ownConsole(), os.TempDir())
}

// waitForOutput is how long the output of a command that was stopped is
// waited for: a child of its shell may still hold it.
const waitForOutput = 2 * time.Second

// run runs cmd and returns what it did. An error is one of starting it.
func run(ctx context.Context, cmd *exec.Cmd) (Run, error) {
	var out, errOut strings.Builder
	cmd.Stdout, cmd.Stderr, cmd.WaitDelay = &out, &errOut, waitForOutput
	start := time.Now()
	err := cmd.Run()
	r := Run{Stdout: out.String(), Stderr: errOut.String(), Start: start, Took: time.Since(start), TimedOut: errors.Is(ctx.Err(), context.DeadlineExceeded)}
	if cmd.ProcessState == nil {
		return r, err
	}
	r.Status = cmd.ProcessState.ExitCode()
	return r, nil
}

// pause waits, or returns early when ctx ends.
func pause(ctx context.Context, d time.Duration) {
	if d <= 0 {
		return
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
	case <-ctx.Done():
	}
}
