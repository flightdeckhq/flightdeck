package agenthook

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

// unreadableFor is how long a kept event that cannot be read holds up the
// ones after it. A virus scanner is done with a file within seconds; a file
// still unreadable after a minute is one this user may not read, left by a
// run under sudo for example.
const unreadableFor = time.Minute

// gateOwed is how much of a gate's time goes to kept events, over all its
// calls of Post: what the design allows for a hook's start. A person waits
// for a gate before each tool call, and with 60 kept events and a server
// that answers in 60 ms one that sent them all took over two seconds.
const gateOwed = 100 * time.Millisecond

// owed is an event that could not be sent, in a file of its own under
// owed/. The file's name begins with the event's place, so the names in
// order are the events in order (keep).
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

// owedSeq keeps two names of one process apart when both have the same place
// and time, which can be when the first was sent and deleted before the
// second is kept.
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

// pending is owedNames without the ones this run passed over.
func (r *Run) pending() []string {
	return slices.DeleteFunc(r.owedNames(), func(name string) bool { return r.passed[name] })
}

// endKept reports whether the end of an earlier run of the session with that
// key is still kept.
func (r *Run) endKept(key string) bool {
	return slices.ContainsFunc(r.pending(), func(name string) bool {
		var o owed
		found, _ := r.state.read(filepath.Join(owedDir, name), &o)
		return found && o.Type == sessionEnd && o.Session == key
	})
}

// owedName names the file of an event with that place, kept at that time.
func owedName(place int64, at time.Time) string {
	return fmt.Sprintf("%020d-%020d-%d-%06d%s", place, at.UnixNano(), os.Getpid(), owedSeq.Add(1), jsonSuffix)
}

// placeOf is the place of the event in a file of that name, and when it was
// kept: 0 and 1970 for a name that does not say.
func placeOf(name string) (place int64, kept time.Time) {
	first, rest, _ := strings.Cut(name, "-")
	second, _, _ := strings.Cut(rest, "-")
	place, _ = strconv.ParseInt(first, 10, 64)
	at, _ := strconv.ParseInt(second, 10, 64)
	return place, time.Unix(0, at)
}

// keep stores an event for a later hook and drops the oldest past maxOwed.
// It does not wait for the lock: the hook's time may be over.
func (r *Run) keep(o owed) error {
	// The event's place is the time, but always behind those that are there:
	// another hook can have kept one within this tick of the clock, up to
	// 16 ms on Windows, or before the clock was set back.
	now := time.Now()
	place := now.UnixNano()
	for _, name := range r.owedNames() {
		last, _ := placeOf(name)
		place = max(place, last+1)
	}
	name := owedName(place, now)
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
// it; the others wait. One that cannot be read is left out once it has been
// kept for unreadableFor.
func (r *Run) sendOwed(ctx context.Context) bool {
	if !r.maySend(ctx) {
		return false
	}
	if len(r.pending()) == 0 {
		return true
	}
	lock, err := r.state.lock(ctx, owedLock)
	if err != nil {
		return false
	}
	defer lock.Release()
	defer r.dropHeld(ctx) // under the lock, or another hook sends them again
	// Again until none is left: another hook may keep one meanwhile.
	for {
		names := r.pending()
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

// sendOwedBriefly sends kept events within what is left of gateOwed. The
// first that does not finish in it, and those after it, stay kept.
func (r *Run) sendOwedBriefly(ctx context.Context) {
	start := time.Now()
	ctx, cancel := context.WithTimeout(ctx, gateOwed-r.gateSpent)
	defer cancel()
	r.sendOwed(ctx)
	r.gateSpent += time.Since(start)
}

// sendOne sends one kept event and deletes it, or only deletes one that can
// no longer be sent. False ends the sending for now.
func (r *Run) sendOne(ctx context.Context, name string) bool {
	var o owed
	found, err := r.state.read(filepath.Join(owedDir, name), &o)
	if err != nil {
		// The clock may have been set back since.
		_, kept := placeOf(name)
		age := time.Since(kept).Abs()
		if age < unreadableFor {
			return false
		}
		if age < owedFor {
			r.pass(name)
		} else {
			r.drop(name)
		}
		return true
	}
	if found && o.Server == r.base && time.Since(o.At) < owedFor {
		if !r.maySend(ctx) || !r.inTime(ctx) {
			return false
		}
		switch r.send(ctx, o.Session, eventsPath, o.Event) {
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
	r.drop(name)
	return true
}

// inTime reports whether a request that takes as long as the longest of this
// run is answered before ctx ends. The server may have taken one that is
// given up: the event goes again, and a directive in its answer is lost.
func (r *Run) inTime(ctx context.Context) bool {
	end, limited := ctx.Deadline()
	return !limited || time.Until(end) > r.longest
}

// drop deletes a kept event that is done with. One whose file stays is
// passed over at once, because a gate has little time for those behind it,
// and is left to dropHeld.
func (r *Run) drop(name string) {
	if gone(os.Remove(r.owedPath(name))) != nil {
		r.pass(name)
		r.held = append(r.held, name)
	}
}

// dropHeld tries again to delete the files that drop could not, all of them
// together renameTries times at most and never past ctx. An event whose file
// stays all the same is sent again by the next hook, and by its id the
// server stores it once.
func (r *Run) dropHeld(ctx context.Context) {
	for i := 0; i < renameTries && len(r.held) > 0; i++ {
		select {
		case <-ctx.Done():
			return
		case <-time.After(lockPoll):
		}
		r.held = slices.DeleteFunc(r.held, func(name string) bool { return gone(os.Remove(r.owedPath(name))) == nil })
	}
}

// pass leaves a kept event to later hooks.
func (r *Run) pass(name string) {
	if r.passed == nil {
		r.passed = map[string]bool{}
	}
	r.passed[name] = true
}
