package agenthook

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"time"
)

// owed is an event that could not be sent, in a file of its own under
// owed/. The file's name begins with the time it was kept, so the names in
// order are the events in order.
type owed struct {
	// Server is the base URL it was for. Connect may have saved another
	// since, which must not get it.
	Server string `json:"server"`
	// Session is the key of its session's state.
	Session string          `json:"session"`
	Type    string          `json:"type"`
	At      time.Time       `json:"at"`
	Event   json.RawMessage `json:"event"`
}

// owedSeq tells apart the events one process keeps within one tick of the
// clock.
var owedSeq atomic.Uint32

func (r *Run) owedPath(name string) string { return filepath.Join(r.state.dir, owedDir, name) }

// owedNames lists the kept events, oldest first.
func (r *Run) owedNames() []string {
	entries, _ := os.ReadDir(filepath.Join(r.state.dir, owedDir)) // in the order of their names
	var names []string
	for _, e := range entries {
		if strings.HasSuffix(e.Name(), jsonSuffix) {
			names = append(names, e.Name())
		}
	}
	return names
}

// keep stores an event for a later hook and drops the oldest past maxOwed.
// It does not wait for the lock: the hook's time may be over.
func (r *Run) keep(o owed) error {
	name := fmt.Sprintf("%020d-%d-%06d%s", time.Now().UnixNano(), os.Getpid(), owedSeq.Add(1), jsonSuffix)
	if err := r.state.write(filepath.Join(owedDir, name), o); err != nil {
		return err
	}
	names := r.owedNames()
	for len(names) > maxOwed {
		_ = os.Remove(r.owedPath(names[0]))
		names = names[1:]
	}
	return nil
}

// sendOwed sends the kept events in order and reports whether none is
// left, so that the caller's own event may follow. One hook at a time does
// it; the others wait.
func (r *Run) sendOwed(ctx context.Context) bool {
	if !r.maySend(ctx) {
		return false
	}
	if len(r.owedNames()) == 0 {
		return true
	}
	lock, err := r.state.lock(ctx, owedLock)
	if err != nil {
		return false
	}
	defer lock.Release()
	// Again until none is left: another hook may keep one meanwhile.
	for {
		names := r.owedNames()
		if len(names) == 0 {
			return true
		}
		for _, name := range names {
			if !r.sendOne(ctx, name) {
				return false
			}
		}
	}
}

// sendOne sends one kept event and deletes it, or only deletes one that can
// no longer be sent. False ends the sending for now.
func (r *Run) sendOne(ctx context.Context, name string) bool {
	var o owed
	found, err := r.state.read(filepath.Join(owedDir, name), &o)
	if err != nil {
		return false
	}
	if found && o.Server == r.base && time.Since(o.At) < owedFor {
		if !r.maySend(ctx) {
			return false
		}
		switch r.send(ctx, eventsPath, o.Event) {
		case failed:
			return false
		case accepted:
			// Only what the start changes: a write per event would make a
			// long queue slow, and the hook's own event follows.
			if o.Type == sessionStart {
				r.answered(ctx, o.Session, o.Type)
			}
		}
	}
	return gone(os.Remove(r.owedPath(name))) == nil
}
