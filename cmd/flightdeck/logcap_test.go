//go:build unix

package main

import (
	"bytes"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// logLine is one line of a log the tests fill.
const logLine = "time=2026-12-25T10:00:00Z level=INFO msg=\"a line of the service's log\"\n"

// fillLog writes a log of at least size bytes to path: a first line of
// its own, then whole lines.
func fillLog(t *testing.T, path, first string, size int) []byte {
	t.Helper()
	content := []byte(first + "\n" + strings.Repeat(logLine, size/len(logLine)+1))
	if err := os.WriteFile(path, content, 0o644); err != nil {
		t.Fatal(err)
	}
	return content
}

// openOutput opens path as launchd opens the agent's log, with extra
// flags (os.O_APPEND), closed with the test.
func openOutput(t *testing.T, path string, extra int) *os.File {
	t.Helper()
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|extra, 0o644)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = f.Close() })
	return f
}

func readFile(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func assertNoPreviousLog(t *testing.T, path string) {
	t.Helper()
	for _, p := range []string{previousLog(path), previousLog(path) + ".tmp"} {
		if _, err := os.Lstat(p); !os.IsNotExist(err) {
			t.Errorf("%s is there (%v)", p, err)
		}
	}
}

func TestLogCap_MovesALogAboveTheCapAsideAndTheNextLineStartsTheFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), datadir.ServiceLogFile)
	first := fillLog(t, path, "the first log", maxLogBytes)
	out := openOutput(t, path, os.O_APPEND)
	// A copy a kill cut short is no obstacle.
	if err := os.WriteFile(previousLog(path)+".tmp", []byte("half"), 0o600); err != nil {
		t.Fatal(err)
	}
	log := outputLog{stdout: out, stderr: openOutput(t, path, os.O_APPEND), path: path}
	size, err := log.moveAside()
	if err != nil || size != int64(len(first)) {
		t.Fatalf("moveAside = %d, %v; want %d", size, err, len(first))
	}
	if got := readFile(t, previousLog(path)); !bytes.Equal(got, first) {
		t.Errorf("the log moved aside has %d bytes, want the %d of the log", len(got), len(first))
	}
	if info, err := os.Stat(previousLog(path)); err != nil || info.Mode().Perm() != 0o600 {
		t.Errorf("the log moved aside: %v, %v; want mode 0600", info, err)
	}
	if _, err := os.Lstat(previousLog(path) + ".tmp"); !os.IsNotExist(err) {
		t.Errorf("the temporary copy is still there (%v)", err)
	}
	for _, f := range []*os.File{log.stdout, log.stderr} {
		if _, err := f.WriteString("next\n"); err != nil {
			t.Fatal(err)
		}
	}
	if got := string(readFile(t, path)); got != "next\nnext\n" {
		t.Errorf("the emptied log holds %d bytes, want the two new lines only", len(got))
	}

	// A second time, the new part replaces the earlier one.
	second := fillLog(t, path, "the second log", maxLogBytes)
	if size, err := log.moveAside(); err != nil || size == 0 {
		t.Fatalf("the second moveAside = %d, %v", size, err)
	}
	if got := readFile(t, previousLog(path)); !bytes.Equal(got, second) {
		t.Error("the second part did not replace the first")
	}
}

func TestLogCap_KeepsTheEndOfALogThatGrewForMonths(t *testing.T) {
	path := filepath.Join(t.TempDir(), datadir.ServiceLogFile)
	whole := fillLog(t, path, "the oldest line", maxPreviousLogBytes+maxLogBytes)
	out := openOutput(t, path, os.O_APPEND)
	if size, err := (outputLog{stdout: out, stderr: out, path: path}).moveAside(); err != nil || size != int64(len(whole)) {
		t.Fatalf("moveAside = %d, %v; want %d", size, err, len(whole))
	}
	got := readFile(t, previousLog(path))
	if len(got) > maxPreviousLogBytes || len(got) < maxPreviousLogBytes-len(logLine) {
		t.Errorf("kept %d bytes, want the last %d less a part of a line", len(got), maxPreviousLogBytes)
	}
	if !bytes.HasSuffix(whole, got) || !bytes.HasPrefix(got, []byte(logLine)) {
		t.Errorf("what was kept is not the log's end from the start of a line: it opens with %q", got[:min(len(got), 80)])
	}
}

// Every output that is not the service's own log, opened for append, is
// left as it is.
func TestLogCap_LeavesEveryOtherOutputAlone(t *testing.T) {
	for _, tc := range []struct {
		name string
		// outputs returns stdout and stderr for a log at path.
		outputs func(t *testing.T, path string) (stdout, stderr *os.File)
		size    int
	}{
		{"at the cap or below", func(t *testing.T, path string) (*os.File, *os.File) {
			f := openOutput(t, path, os.O_APPEND)
			return f, f
		}, maxLogBytes / 2},
		{"another file", func(t *testing.T, path string) (*os.File, *os.File) {
			other := filepath.Join(t.TempDir(), "my.log")
			fillLog(t, other, "the user's", maxLogBytes)
			f := openOutput(t, other, os.O_APPEND)
			t.Cleanup(func() {
				if info, err := os.Stat(other); err != nil || info.Size() <= maxLogBytes {
					t.Errorf("the user's own file was cut: %v, %v", info, err)
				}
			})
			return f, f
		}, maxLogBytes},
		{"a pipe", func(t *testing.T, _ string) (*os.File, *os.File) {
			r, w, err := os.Pipe()
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _, _ = r.Close(), w.Close() })
			return w, w
		}, maxLogBytes},
		{"a character device, as a terminal is", func(t *testing.T, _ string) (*os.File, *os.File) {
			f := openOutput(t, os.DevNull, 0)
			return f, f
		}, maxLogBytes},
		{"not opened for append", func(t *testing.T, path string) (*os.File, *os.File) {
			f := openOutput(t, path, 0)
			return f, f
		}, maxLogBytes},
		{"stdout on it not opened for append", func(t *testing.T, path string) (*os.File, *os.File) {
			return openOutput(t, path, 0), openOutput(t, path, os.O_APPEND)
		}, maxLogBytes},
		{"stderr on it not opened for append", func(t *testing.T, path string) (*os.File, *os.File) {
			return openOutput(t, path, os.O_APPEND), openOutput(t, path, 0)
		}, maxLogBytes},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), datadir.ServiceLogFile)
			want := fillLog(t, path, "first", tc.size)
			stdout, stderr := tc.outputs(t, path)
			if size, err := (outputLog{stdout: stdout, stderr: stderr, path: path}).moveAside(); err != nil || size != 0 {
				t.Fatalf("moveAside = %d, %v; want nothing done", size, err)
			}
			if got := readFile(t, path); !bytes.Equal(got, want) {
				t.Errorf("the log changed: %d bytes, want %d", len(got), len(want))
			}
			assertNoPreviousLog(t, path)
		})
	}
}

// A log in the data dir that this process may not read is no error while
// its output goes to another file, however large that one is.
func TestLogCap_AnUnreadableLogIsNoErrorWhenTheOutputIsAnotherFile(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root reads every file")
	}
	dir := t.TempDir()
	path, other := filepath.Join(dir, datadir.ServiceLogFile), filepath.Join(dir, "my.log")
	if err := os.WriteFile(path, []byte("not ours to read\n"), 0o200); err != nil {
		t.Fatal(err)
	}
	fillLog(t, other, "the user's", maxLogBytes)
	out := openOutput(t, other, os.O_APPEND)
	if size, err := (outputLog{stdout: out, stderr: out, path: path}).moveAside(); err != nil || size != 0 {
		t.Fatalf("moveAside = %d, %v; want nothing done", size, err)
	}
	assertNoPreviousLog(t, path)
}

// When the copy cannot be made, the log keeps its lines.
func TestLogCap_ACopyThatFailsLeavesTheLog(t *testing.T) {
	path := filepath.Join(t.TempDir(), datadir.ServiceLogFile)
	want := fillLog(t, path, "first", maxLogBytes)
	// A directory that is not empty cannot be renamed over.
	if err := os.MkdirAll(filepath.Join(previousLog(path), "x"), 0o700); err != nil {
		t.Fatal(err)
	}
	out := openOutput(t, path, os.O_APPEND)
	if _, err := (outputLog{stdout: out, stderr: out, path: path}).moveAside(); err == nil {
		t.Error("no error from a copy that cannot be put in place")
	}
	if got := readFile(t, path); !bytes.Equal(got, want) {
		t.Errorf("the log was cut without a copy: %d bytes, want %d", len(got), len(want))
	}
	if _, err := os.Lstat(previousLog(path) + ".tmp"); !os.IsNotExist(err) {
		t.Errorf("the temporary copy is still there (%v)", err)
	}
}

func TestLogCap_ARunningServerLooksAgain(t *testing.T) {
	path := filepath.Join(t.TempDir(), datadir.ServiceLogFile)
	out := openOutput(t, path, os.O_APPEND)
	want := fillLog(t, path, "grown while it ran", maxLogBytes)
	stop := outputLog{stdout: out, stderr: out, path: path}.keepCapped(pollInterval)
	defer stop()
	waitFor(t, "the log to be moved aside", logTimeout, func() bool {
		info, err := os.Stat(path)
		return err == nil && info.Size() == 0
	})
	if got := readFile(t, previousLog(path)); !bytes.Equal(got, want) {
		t.Errorf("the log moved aside has %d bytes, want %d", len(got), len(want))
	}
}

// The binary itself, its output appended to the log as launchd appends
// it: the start moves the full log aside before its first line, and the
// log holds this start from its first byte.
func TestLogCap_TheBinaryCapsItsLogAtStart(t *testing.T) {
	skipWithoutSignals(t)
	dir := tempDir(t)
	path := filepath.Join(dir, datadir.ServiceLogFile)
	want := fillLog(t, path, "the start before", maxLogBytes)
	port := freePort(t)
	cmd, _ := command("--port", port, "--data-dir", dir)
	out := openOutput(t, path, os.O_APPEND)
	cmd.Stdout, cmd.Stderr = out, out
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	stopped := false
	t.Cleanup(func() {
		if !stopped {
			_ = cmd.Process.Kill()
			<-done
		}
	})
	waitFor(t, "the binary to serve", startTimeout, func() bool {
		resp, err := http.Get("http://127.0.0.1:" + port + "/api/health")
		if err != nil {
			return false
		}
		_ = resp.Body.Close()
		return resp.StatusCode == http.StatusOK
	})
	if got := readFile(t, previousLog(path)); !bytes.Equal(got, want) {
		t.Errorf("the log moved aside has %d bytes, want the %d of the start before", len(got), len(want))
	}
	log := readFile(t, path)
	if len(log) > maxLogBytes || bytes.IndexByte(log, 0) >= 0 || !bytes.Contains(log[:min(len(log), 200)], []byte("the log reached its size limit")) ||
		!bytes.Contains(log, []byte(startupBlockEnd)) {
		t.Errorf("the log does not hold this start from its first byte: %d bytes, opening with %q", len(log), log[:min(len(log), 200)])
	}
	if err := cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-done:
		stopped = true
		if err != nil {
			t.Errorf("the binary's exit: %v", err)
		}
	case <-time.After(stopTimeout):
		t.Fatalf("the binary did not exit within %s", stopTimeout)
	}
}
