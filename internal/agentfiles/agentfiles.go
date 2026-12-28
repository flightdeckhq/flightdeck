// Package agentfiles keeps what `flightdeck connect` saved for a coding
// agent whose integration has no options of its own: one JSON file per
// agent in the built-in data dir, written by connect and read by the hooks
// and plugins it installed. ARCHITECTURE.md (Coding agents > Saved
// choices) states the format and the rules.
package agentfiles

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"

	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// Version is the format this binary writes, and the newest it reads.
const Version = 1

const (
	// maxBytes bounds the file read. It is under a kilobyte, plus what a
	// connector keeps of the settings it replaced.
	maxBytes = 1 << 20

	// homeDigits is how many hex digits of a moved home's hash name its
	// files: 48 bits, far past what one user's few homes can collide in.
	homeDigits = 12

	fileSuffix = ".json"
	tempSuffix = ".tmp"
)

// ErrNewer marks a file that a later flightdeck wrote in a format this one
// does not know. It is left alone.
var ErrNewer = errors.New("saved by a newer flightdeck")

// rename is os.Rename, replaced by the test of a crash before it.
var rename = os.Rename

// File is what connect saved for one agent.
type File struct {
	Version int `json:"version"`
	// Server is where the agent reports. API is the query API's address,
	// "" when it is at <server>/api. Token is "" for a server on this
	// machine that takes the development token.
	Server string `json:"server"`
	API    string `json:"api"`
	Token  string `json:"token"`
	// User, Hostname and Flavor are who the agent is.
	User     string `json:"user"`
	Hostname string `json:"hostname"`
	Flavor   string `json:"flavor"`
	// CapturePrompts and CaptureToolInputs say which content may leave the
	// machine, Enforcement whether stops and token budgets are on.
	CapturePrompts    bool `json:"capture_prompts"`
	CaptureToolInputs bool `json:"capture_tool_inputs"`
	Enforcement       bool `json:"enforcement"`
	// BillingMode is "metered", "subscription" or "local", "" when the
	// integration detects it.
	BillingMode string `json:"billing_mode"`
	// WrittenBy is the version of the flightdeck that wrote the file.
	WrittenBy string `json:"written_by"`
	// Agent is what one connector keeps for itself.
	Agent json.RawMessage `json:"agent,omitempty"`
}

// Place is where one agent's file and state are.
type Place struct {
	// File is the absolute path of the saved file.
	File string
	// State is the folder for what the integration keeps between runs. It
	// is made by whoever first writes there, with mode 0700.
	State string
}

// At returns the place of the agent with that connector id. home is the
// folder of the agent's configuration and usual the one it has when
// nothing moved it; a home that is not the usual one has files of its own.
func At(id, home, usual string) (Place, error) {
	root, err := filepath.Abs(filepath.Join(datadir.Default(), datadir.AgentsDir))
	if err != nil {
		return Place{}, fmt.Errorf("find the folder for %s: %w", id, err)
	}
	name := id
	if home != "" {
		if home, err = filepath.Abs(home); err != nil {
			return Place{}, fmt.Errorf("find the folder for %s: %w", id, err)
		}
		if home != filepath.Clean(usual) {
			sum := sha256.Sum256([]byte(home))
			name += "-" + hex.EncodeToString(sum[:])[:homeDigits]
		}
	}
	return Of(filepath.Join(root, name+fileSuffix))
}

// Of returns the place whose saved file is at path, the one an installed
// hook names in its command. That command is in a file others can edit,
// and Remove deletes the folder named after path: so path must be a file
// that At could have named in some data dir, or it is refused.
func Of(path string) (Place, error) {
	name, isJSON := strings.CutSuffix(filepath.Base(path), fileSuffix)
	if !filepath.IsAbs(path) || path != filepath.Clean(path) || !isJSON || strings.Trim(name, ".") == "" ||
		filepath.Base(filepath.Dir(path)) != datadir.AgentsDir {
		return Place{}, fmt.Errorf("%q is not a file flightdeck connect saves an agent in", path)
	}
	return Place{File: path, State: strings.TrimSuffix(path, fileSuffix)}, nil
}

// Load reads the saved file. The error is fs.ErrNotExist when there is
// none and ErrNewer when a later flightdeck wrote it; no error quotes a
// value from the file.
func (p Place) Load() (File, error) {
	f, err := p.load()
	if err != nil {
		return File{}, fmt.Errorf("read %s: %w", p.File, err)
	}
	return f, nil
}

func (p Place) load() (File, error) {
	info, err := os.Stat(p.File)
	if err != nil {
		return File{}, bare(err)
	}
	if !info.Mode().IsRegular() {
		return File{}, errors.New("not a regular file")
	}
	r, err := os.Open(p.File)
	if err != nil {
		return File{}, bare(err)
	}
	defer func() { _ = r.Close() }()
	data, err := io.ReadAll(io.LimitReader(r, maxBytes+1))
	if err != nil {
		return File{}, bare(err)
	}
	if len(data) > maxBytes {
		return File{}, fmt.Errorf("larger than %d bytes", maxBytes)
	}
	// The version first: a later format may give another member another
	// type.
	var head struct {
		Version   int    `json:"version"`
		WrittenBy string `json:"written_by"`
	}
	if err := json.Unmarshal(data, &head); err != nil {
		return File{}, errors.New("not a file flightdeck connect wrote")
	}
	switch {
	case head.Version > Version:
		return File{}, fmt.Errorf("%w (%q), so it is left as it is: upgrade this flightdeck", ErrNewer, head.WrittenBy)
	case head.Version < 1:
		return File{}, errors.New("not a file flightdeck connect wrote")
	}
	var f File
	if err := json.Unmarshal(data, &f); err != nil {
		return File{}, errors.New("not a file flightdeck connect wrote")
	}
	return f, nil
}

// bare is err without the operation and path os puts in front, which the
// caller names itself.
func bare(err error) error {
	var path *fs.PathError
	if errors.As(err, &path) {
		return path.Err
	}
	return err
}

// Save writes f in this binary's format, through a temporary file renamed
// over the old one, so a crash leaves the old file whole. The folder is
// made when it is missing. A file that a later flightdeck wrote is not
// replaced: ErrNewer.
func (p Place) Save(f File) error {
	if _, err := p.Load(); errors.Is(err, ErrNewer) {
		return err
	}
	f.Version = Version
	data, err := json.MarshalIndent(f, "", "  ")
	if err != nil {
		return fmt.Errorf("write %s: %w", p.File, err)
	}
	dir := filepath.Dir(p.File)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("create %s: %w", dir, err)
	}
	// The folder is connect's alone; one that was there may be wider.
	if err := os.Chmod(dir, 0o700); err != nil {
		return fmt.Errorf("create %s: %w", dir, err)
	}
	if err := p.sweep(); err != nil {
		return err
	}
	if err := p.replace(append(data, '\n')); err != nil {
		return fmt.Errorf("write %s: %w", p.File, err)
	}
	return nil
}

func (p Place) replace(data []byte) error {
	// CreateTemp makes the file 0600.
	tmp, err := os.CreateTemp(filepath.Dir(p.File), p.tempPrefix()+"*"+tempSuffix)
	if err != nil {
		return err
	}
	_, err = tmp.Write(data)
	if err == nil {
		// Without it a power cut after the rename can leave an empty file.
		err = tmp.Sync()
	}
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = rename(tmp.Name(), p.File)
	}
	if err != nil {
		_ = os.Remove(tmp.Name())
	}
	return err
}

// Remove deletes the saved file, then the state folder, and the folder of
// all agents when that leaves it empty. The file goes first: without it
// the integration does nothing. Nothing there is no error.
func (p Place) Remove() error {
	if err := os.Remove(p.File); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return fmt.Errorf("delete %s: %w", p.File, bare(err))
	}
	if err := p.sweep(); err != nil {
		return err
	}
	if err := os.RemoveAll(p.State); err != nil {
		return fmt.Errorf("delete %s: %w", p.State, bare(err))
	}
	_ = os.Remove(filepath.Dir(p.File)) // refused while another agent is saved
	return nil
}

func (p Place) tempPrefix() string { return "." + filepath.Base(p.File) + "." }

// sweep deletes the temporary files that a crash left, which may hold a
// token. One of a connect running at this moment goes too; that one's
// rename then fails and says so.
func (p Place) sweep() error {
	entries, err := os.ReadDir(filepath.Dir(p.File))
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("read %s: %w", filepath.Dir(p.File), bare(err))
	}
	for _, e := range entries {
		if !strings.HasPrefix(e.Name(), p.tempPrefix()) || !strings.HasSuffix(e.Name(), tempSuffix) {
			continue
		}
		path := filepath.Join(filepath.Dir(p.File), e.Name())
		if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
			return fmt.Errorf("delete %s: %w", path, bare(err))
		}
	}
	return nil
}

// The variables that can narrow what is saved.
const (
	CapturePromptsVar    = "FLIGHTDECK_CAPTURE_PROMPTS"
	CaptureToolInputsVar = "FLIGHTDECK_CAPTURE_TOOL_INPUTS"
	EnforcementVar       = "FLIGHTDECK_ENFORCEMENT"
)

// ForRun is f as one run of the agent follows it: a variable can turn
// content or stops off for the run. None can turn either on, and none
// changes the server, the token or who the agent is. ownTelemetry is true
// for an agent whose content travels in its own telemetry, which no
// variable of ours reaches: content then stays as saved.
func (f File) ForRun(getenv func(string) string, ownTelemetry bool) File {
	if !ownTelemetry {
		if TurnedOff(getenv(CapturePromptsVar)) {
			f.CapturePrompts, f.CaptureToolInputs = false, false
		}
		if TurnedOff(getenv(CaptureToolInputsVar)) {
			f.CaptureToolInputs = false
		}
	}
	if TurnedOff(getenv(EnforcementVar)) {
		f.Enforcement = false
	}
	return f
}

// TurnedOff reports whether a variable's value turns its switch off, by
// the words the Claude Code plugin takes. Unset or anything else does not.
func TurnedOff(value string) bool {
	switch strings.ToLower(strings.TrimSpace(value)) {
	case "false", "0", "no", "off":
		return true
	}
	return false
}
