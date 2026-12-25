package agenthook

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// The names in an agent's state folder.
const (
	sharedFile  = "agent.json"
	stateLock   = "state.lock"
	owedLock    = "owed.lock"
	sessionsDir = "sessions"
	owedDir     = "owed"
	stopsDir    = "stops"
	jsonSuffix  = ".json"
	tempSuffix  = ".tmp"
)

const (
	day = 24 * time.Hour

	// keepFiles is how long a file nobody touched is kept: longer than a
	// person leaves a conversation before resuming it.
	keepFiles = 30 * day

	// keepStops is how long a stop is kept. A conversation without an end
	// can be opened again after months and must still be stopped.
	keepStops = 365 * day

	// sweepEvery is how often old files are looked for.
	sweepEvery = day

	// lockPoll is how often a held lock is tried again. A holder of the
	// state's lock is done within a millisecond or two.
	lockPoll = 2 * time.Millisecond

	// renameTries bounds the attempts to replace a file, lockPoll apart. On
	// Windows a reader or a virus scanner that has the file open makes one
	// fail.
	renameTries = 50
)

// state is what an agent's hooks keep between runs, in the folder beside
// the saved file. No file in it holds what a person, a model or a tool
// wrote.
type state struct{ dir string }

// shared is agent.json: what holds for all of an agent's hooks.
type shared struct {
	// PausedUntil is when requests may be made again after one got no
	// answer.
	PausedUntil time.Time `json:"paused_until,omitzero"`
	// TokenRefused is when the server last refused the token, zero once it
	// accepted a request.
	TokenRefused time.Time `json:"token_refused,omitzero"`
	// Swept is when old files were last looked for.
	Swept time.Time `json:"swept,omitzero"`
}

// session is the file of one session.
type session struct {
	// Started is true once the server accepted the session's start.
	Started bool `json:"started"`
	// Contact is when the server last answered for the session.
	Contact time.Time `json:"contact,omitzero"`
	// Agent is what the agent's handler keeps.
	Agent json.RawMessage `json:"agent,omitempty"`
}

// sessionKey names a session's files: the SHA-256 of the agent's own id,
// which can hold any character.
func sessionKey(id string) string {
	sum := sha256.Sum256([]byte(id))
	return hex.EncodeToString(sum[:])
}

func sessionPath(key string) string { return filepath.Join(sessionsDir, key+jsonSuffix) }

// lock takes one of the folder's locks, waiting for its holder until ctx
// ends.
func (s state) lock(ctx context.Context, name string) (*datadir.Lock, error) {
	if err := os.MkdirAll(s.dir, 0o700); err != nil {
		return nil, err
	}
	for {
		l, err := datadir.Acquire(filepath.Join(s.dir, name))
		if err == nil || !errors.As(err, new(*datadir.InUseError)) {
			return l, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(lockPoll):
		}
	}
}

// read decodes a file of the folder into v and reports whether it was
// there. One that is no JSON counts as missing: the hooks go on without
// what it held. The error is a file that could not be read, on Windows
// because a virus scanner has it open, and may be read a moment later.
func (s state) read(name string, v any) (found bool, err error) {
	data, err := os.ReadFile(filepath.Join(s.dir, name))
	if err != nil {
		return false, gone(err)
	}
	return json.Unmarshal(data, v) == nil, nil
}

// write replaces a file of the folder through a temporary one, so a reader
// sees the old file or the new one.
func (s state) write(name string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	path := filepath.Join(s.dir, name)
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	// CreateTemp makes the file 0600.
	tmp, err := os.CreateTemp(filepath.Dir(path), "*"+tempSuffix)
	if err != nil {
		return err
	}
	_, err = tmp.Write(data)
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	for i := 0; err == nil; i++ {
		if err = os.Rename(tmp.Name(), path); err == nil {
			return nil
		}
		if i < renameTries {
			time.Sleep(lockPoll)
			err = nil
		}
	}
	_ = os.Remove(tmp.Name())
	return err
}

// update changes one file of the folder under the lock. v starts as the
// file's content, or as it is when there is none. Nothing is written when
// change returns false, or over a file that could not be read.
func (s state) update(ctx context.Context, name string, v any, change func() bool) error {
	l, err := s.lock(ctx, stateLock)
	if err != nil {
		return err
	}
	defer l.Release()
	if _, err := s.read(name, v); err != nil {
		return err
	}
	if !change() {
		return nil
	}
	return s.write(name, v)
}

func (s state) shared() shared {
	var v shared
	_, _ = s.read(sharedFile, &v)
	return v
}

// Load reads what the handler keeps for the session with the agent's own
// id into v, and reports whether anything was kept.
func (r *Run) Load(id string, v any) bool {
	var f session
	_, _ = r.state.read(sessionPath(sessionKey(id)), &f)
	return len(f.Agent) > 0 && json.Unmarshal(f.Agent, v) == nil
}

// Update changes what the handler keeps for a session. v is filled with
// what is kept, change alters it, and it is written back; no other hook
// changes the file in between. Nothing a person, a model or a tool wrote
// may be in v.
func (r *Run) Update(ctx context.Context, id string, v any, change func()) error {
	var f session
	var failed error
	key := sessionKey(id)
	r.meet(key)
	err := r.state.update(ctx, sessionPath(key), &f, func() bool {
		if len(f.Agent) > 0 {
			if failed = json.Unmarshal(f.Agent, v); failed != nil {
				return false
			}
		}
		change()
		f.Agent, failed = json.Marshal(v)
		return failed == nil
	})
	return errors.Join(err, failed)
}

// Forget deletes what is kept for a session, but not its stop.
func (r *Run) Forget(id string) error {
	return gone(os.Remove(filepath.Join(r.state.dir, sessionPath(sessionKey(id)))))
}

func gone(err error) error {
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return err
}

func (s state) stopPath(id string) string {
	return filepath.Join(s.dir, stopsDir, sessionKey(id))
}

// Stop records that a session was stopped. first is true for the one hook
// that recorded it.
func (r *Run) Stop(id string) (first bool, err error) {
	path := r.state.stopPath(id)
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return false, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if errors.Is(err, fs.ErrExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, f.Close()
}

// Stopped reports whether a session was stopped.
func (r *Run) Stopped(id string) bool {
	_, err := os.Stat(r.state.stopPath(id))
	return err == nil
}

// LiftStop lets a stopped session go on.
func (r *Run) LiftStop(id string) error { return gone(os.Remove(r.state.stopPath(id))) }

// TokenRefused is when the server last refused the token of the agent
// saved at p, zero when it did not or connect saved the agent since.
func TokenRefused(p agentfiles.Place) time.Time {
	at := state{dir: p.State}.shared().TokenRefused
	if info, err := os.Stat(p.File); err != nil || info.ModTime().After(at) {
		return time.Time{}
	}
	return at
}

// sweep deletes, at most once a day, the files nobody touched for a long
// time.
func (s state) sweep(ctx context.Context) {
	now := time.Now()
	if ctx.Err() != nil || now.Sub(s.shared().Swept).Abs() < sweepEvery {
		return
	}
	var v shared
	due := false
	err := s.update(ctx, sharedFile, &v, func() bool {
		due = now.Sub(v.Swept).Abs() >= sweepEvery // another hook may have been first
		v.Swept = now
		return due
	})
	if err != nil || !due {
		return
	}
	_ = filepath.WalkDir(s.dir, func(path string, d fs.DirEntry, err error) error {
		if ctx.Err() != nil {
			return fs.SkipAll
		}
		if err != nil || d.IsDir() || strings.HasSuffix(path, ".lock") {
			return nil
		}
		keep := keepFiles
		if filepath.Dir(path) == filepath.Join(s.dir, stopsDir) {
			keep = keepStops
		}
		if info, err := d.Info(); err == nil && now.Sub(info.ModTime()) > keep {
			_ = os.Remove(path)
		}
		return nil
	})
}
