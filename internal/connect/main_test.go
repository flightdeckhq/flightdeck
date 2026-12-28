package connect

import (
	"io"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/flightdeckhq/flightdeck/internal/connect/fakeagent"
	"github.com/flightdeckhq/flightdeck/internal/connect/fakeclaude"
)

// TestMain runs the tests, or, in a copy of this test binary named
// claude.exe, the Go stand-in for Claude Code's CLI (fakeclaude) that the
// Windows run of these tests drives, or in one named after another agent
// that agent's stand-in (fakeagent).
func TestMain(m *testing.M) {
	if fakeclaude.Is() {
		os.Exit(fakeclaude.Main(os.Args[1:], os.Stdin, os.Stdout, os.Stderr))
	}
	if fakeagent.Is() {
		os.Exit(fakeagent.Main(os.Args[1:], os.Stdin, os.Stdout, os.Stderr))
	}
	code := m.Run()
	if goFake.dir != "" {
		_ = os.RemoveAll(goFake.dir)
	}
	if standIns.dir != "" {
		_ = os.RemoveAll(standIns.dir)
	}
	os.Exit(code)
}

// goFake is the one copy of this test binary as claude.exe, made the
// first time a test needs it: a test binary is megabytes, and every test
// can share the executable while each keeps its own state directory.
var goFake struct {
	once sync.Once
	dir  string
	exe  string
	err  error
}

// goFakeClaude returns the path of the copy, creating it once.
func goFakeClaude(t *testing.T) string {
	t.Helper()
	goFake.once.Do(func() {
		self, err := os.Executable()
		if err != nil {
			goFake.err = err
			return
		}
		if goFake.dir, err = os.MkdirTemp("", "fake-claude-"); err != nil {
			goFake.err = err
			return
		}
		goFake.exe = filepath.Join(goFake.dir, fakeclaude.Name+".exe")
		goFake.err = copyFile(self, goFake.exe)
	})
	if goFake.err != nil {
		t.Fatalf("the Go stand-in claude: %v", goFake.err)
	}
	return goFake.exe
}

// standIns is the folder with the stand-ins of fakeagent, each put there by
// the first test that needs it.
var standIns struct {
	sync.Mutex
	dir  string
	path map[string]string
}

// standIn returns the path of the stand-in for an agent's command.
func standIn(t *testing.T, command string) string {
	t.Helper()
	standIns.Lock()
	defer standIns.Unlock()
	if standIns.dir == "" {
		dir, err := os.MkdirTemp("", "fake-agents-")
		if err != nil {
			t.Fatal(err)
		}
		standIns.dir, standIns.path = dir, map[string]string{}
	}
	if standIns.path[command] == "" {
		path, err := fakeagent.Put(standIns.dir, command)
		if err != nil {
			t.Fatal(err)
		}
		standIns.path[command] = path
	}
	return standIns.path[command]
}

func copyFile(from, to string) error {
	in, err := os.Open(from)
	if err != nil {
		return err
	}
	defer func() { _ = in.Close() }()
	out, err := os.OpenFile(to, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o755)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		_ = out.Close()
		return err
	}
	return out.Close()
}
