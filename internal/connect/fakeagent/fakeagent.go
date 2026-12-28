// Package fakeagent holds the stand-ins for the commands of the coding
// agents other than Claude Code (that one is fakeclaude), which the connect
// tests run on every system. A test puts its own test binary into a folder
// under the agent's name (Put); the binary's TestMain sees that name (Is)
// and runs Main instead of the tests. Another agent is one more entry of
// agents.
//
// FAKE_AGENT holds the faults of a run, with commas between: a mode, or
// mode@step for one step only. An agent names its steps and the modes of
// its own. Every agent has these, looked at in this order:
//
//	hung      starts a child that holds the output, writes its pid to the
//	          file FAKE_AGENT_CHILD names, and both sleep for ten minutes
//	failing   prints an error and exits 1
//	nonsense  prints lines that are no answer and exits 0
//	other     a program of the same name that is not the agent: a usage
//	          error, exit 2
//	old       the agent before it had what connect needs; what that is
//	          differs, so each agent answers it itself
package fakeagent

import (
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"time"
)

const (
	// Faults and Child are the variables above.
	Faults = "FAKE_AGENT"
	Child  = "FAKE_AGENT_CHILD"
)

// sleepArg is the only argument of the child a hung stand-in starts.
const sleepArg = "__fake_agent_sleep__"

// hang is far past any timeout, so only a kill ends it in a test, and it
// ends by itself when the test is gone.
const hang = 10 * time.Minute

// agents is each stand-in by its command's name.
var agents = map[string]func(*stand) int{
	"codex": codex,
}

// stand is one run of a stand-in.
type stand struct {
	args      []string
	in        io.Reader
	out, errw io.Writer
}

func self() (path, name string) {
	path, err := os.Executable()
	if err != nil {
		return "", ""
	}
	return path, strings.TrimSuffix(strings.ToLower(filepath.Base(path)), ".exe")
}

// Is reports whether the running program is a stand-in.
func Is() bool {
	_, name := self()
	return agents[name] != nil
}

// Main runs the stand-in this program is named after and returns its exit
// status.
func Main(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	if slices.Equal(args, []string{sleepArg}) {
		time.Sleep(hang)
		return 0
	}
	_, name := self()
	return agents[name](&stand{args, stdin, stdout, stderr})
}

// Put makes the running test binary the stand-in for command in dir and
// returns its path. It is a hard link, since a test binary is megabytes, or
// a copy where there can be none. Windows cannot delete a link to a running
// program, so there it is always a copy.
func Put(dir, command string) (string, error) {
	if agents[command] == nil {
		return "", fmt.Errorf("no stand-in for %s", command)
	}
	from, err := os.Executable()
	if err != nil {
		return "", err
	}
	to := filepath.Join(dir, command)
	if runtime.GOOS == "windows" {
		to += ".exe"
	} else if os.Link(from, to) == nil {
		return to, nil
	}
	in, err := os.Open(from)
	if err != nil {
		return "", err
	}
	defer func() { _ = in.Close() }()
	out, err := os.OpenFile(to, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o755)
	if err != nil {
		return "", err
	}
	_, err = io.Copy(out, in)
	if cerr := out.Close(); err == nil {
		err = cerr
	}
	return to, err
}

// has reports whether the run has a fault in this step.
func (s *stand) has(mode, step string) bool {
	faults := strings.Split(os.Getenv(Faults), ",")
	return slices.Contains(faults, mode) || slices.Contains(faults, mode+"@"+step)
}

// fault does what every agent does in the shared modes. done is false when
// the step goes on.
func (s *stand) fault(step string) (status int, done bool) {
	switch {
	case s.has("hung", step):
		s.hang()
		return 0, true
	case s.has("failing", step):
		s.fail("Error: simulated failure of %s", step)
		return 1, true
	case s.has("nonsense", step):
		s.print("%%%% 42 {\n[]\nnull\n\"\n")
		return 0, true
	case s.has("other", step):
		s.fail("usage: %s FILE...", filepath.Base(os.Args[0]))
		return 2, true
	}
	return 0, false
}

func (s *stand) hang() {
	s.child()
	time.Sleep(hang)
}

// child starts a process that holds the output and only sleeps.
func (s *stand) child() {
	path, _ := self()
	child := exec.Command(path, sleepArg)
	child.Stdout, child.Stderr = s.out, s.errw
	if err := child.Start(); err != nil {
		s.fail("fake agent: %v", err)
		return
	}
	name := os.Getenv(Child)
	if name == "" {
		return
	}
	// By a rename, so that a test never reads half of it.
	err := os.WriteFile(name+".tmp", []byte(strconv.Itoa(child.Process.Pid)), 0o600)
	if err == nil {
		err = os.Rename(name+".tmp", name)
	}
	if err != nil {
		s.fail("fake agent: %v", err)
	}
}

func (s *stand) print(format string, a ...any) { _, _ = fmt.Fprintf(s.out, format, a...) }
func (s *stand) fail(format string, a ...any)  { _, _ = fmt.Fprintf(s.errw, format+"\n", a...) }
