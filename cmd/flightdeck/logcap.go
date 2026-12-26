package main

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// The cap on the log of the macOS service. launchd appends the server's
// output to a file in the data dir and never cuts it, so the server
// moves it aside itself. On Linux the journal has limits of its own.
const (
	// maxLogBytes is the size above which the log is moved aside. A
	// normal server writes a few lines an hour, and one line per
	// OpenTelemetry export, about half a megabyte a working day for a
	// client that exports every five seconds: ten mebibytes is weeks of
	// that, and small enough to open in an editor.
	maxLogBytes = 10 << 20
	// maxPreviousLogBytes bounds what is kept of the log moved aside.
	// Twice the cap, so an hour's growth past it is never cut, while a log
	// that grew for months before the server capped it does not stay on
	// the disk whole.
	maxPreviousLogBytes = 2 * maxLogBytes
	// logCapInterval is how often a running server looks at the log. The
	// look is two stat calls; an hour of the growth above is far below
	// the cap.
	logCapInterval = time.Hour
)

// outputLog is this process's output and the file it is capped in.
type outputLog struct {
	stdout, stderr *os.File
	// path is the service's log in the data dir.
	path string
}

// capAndReport caps the log and logs what it did.
func (l outputLog) capAndReport() {
	size, err := l.moveAside()
	switch {
	case err != nil:
		slog.Warn("the log has reached its size limit and could not be moved aside; it keeps growing until the next try, within the hour", "log", l.path, "err", err)
	case size > 0:
		slog.Info("the log reached its size limit; the lines before this one are in the file beside it",
			"previous", previousLog(l.path), "bytes", size)
	}
}

// keepCapped caps the log every interval until the returned function is
// called, which waits for a look in progress.
func (l outputLog) keepCapped(interval time.Duration) (stop func()) {
	quit, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-quit:
				return
			case <-ticker.C:
				l.capAndReport()
			}
		}
	}()
	return func() {
		close(quit)
		<-done
	}
}

func previousLog(path string) string {
	return filepath.Join(filepath.Dir(path), datadir.ServiceLogPreviousFile)
}

// moveAside copies the log to the file beside it and empties it when it is
// above maxLogBytes, and returns the size it had; 0 when it did nothing.
//
// It touches the file only when this process's standard output is that
// very file, opened for append: a file the user redirected the output
// into is the user's, and without append mode the next write would land
// at the old offset, behind a hole as large as what was removed.
func (l outputLog) moveAside() (int64, error) {
	out, err := l.stdout.Stat()
	if err != nil || !out.Mode().IsRegular() || out.Size() <= maxLogBytes {
		return 0, nil
	}
	// Compared before the log is opened: one this process may not read is
	// no error while its output goes elsewhere.
	info, err := os.Stat(l.path)
	if errors.Is(err, fs.ErrNotExist) {
		return 0, nil
	}
	if err != nil {
		return 0, err
	}
	if !os.SameFile(info, out) || !appends(l.stdout) {
		return 0, nil
	}
	if info, err := l.stderr.Stat(); err == nil && os.SameFile(info, out) && !appends(l.stderr) {
		return 0, nil
	}
	log, err := os.Open(l.path)
	if err != nil {
		return 0, err
	}
	defer func() { _ = log.Close() }()
	if err := copyLogEnd(log, out.Size(), previousLog(l.path)); err != nil {
		return 0, err
	}
	if err := l.stdout.Truncate(0); err != nil {
		return 0, fmt.Errorf("empty the log: %w", err)
	}
	return out.Size(), nil
}

// copyLogEnd copies the last maxPreviousLogBytes of log, size bytes long,
// to path, from the start of a line, through a temporary file: a copy
// that fails leaves the previous one as it was.
func copyLogEnd(log *os.File, size int64, path string) error {
	from := bufio.NewReader(log)
	if skip := size - maxPreviousLogBytes; skip > 0 {
		if _, err := log.Seek(skip, io.SeekStart); err != nil {
			return err
		}
		if _, err := from.ReadSlice('\n'); err != nil && !errors.Is(err, bufio.ErrBufferFull) && !errors.Is(err, io.EOF) {
			return err
		}
	}
	// One fixed name, so a copy that a kill cut short is replaced by the
	// next one and never adds up.
	tmp := path + ".tmp"
	if err := os.Remove(tmp); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	to, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	_, err = io.Copy(to, from)
	if cerr := to.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Rename(tmp, path)
	}
	if err != nil {
		_ = os.Remove(tmp)
	}
	return err
}
