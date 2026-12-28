// Package channel says where the running flightdeck binary was installed
// from: the path of it that survives an upgrade, or why it has none.
// Whatever writes this binary's path into another program's file (a
// service, a coding agent's hook) finds it here.
package channel

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// Env is what Find reads of the system, so a test replaces each part.
type Env struct {
	// Getenv reads a variable, "" when unset.
	Getenv func(string) string
	// Home is the user's home directory.
	Home string
	// TempDir is the system's temporary directory (os.TempDir).
	TempDir string
	// Executable returns the running binary's path (os.Executable).
	Executable func() (string, error)
}

// Binary is the running binary as Find located it.
type Binary struct {
	// Path is its absolute path, symbolic links resolved, or on a
	// Homebrew install the path Homebrew keeps across upgrades
	// (<prefix>/opt/flightdeck/bin/flightdeck).
	Path string
	// Homebrew is true for a Homebrew install.
	Homebrew bool
	// Cache names the cache Path is in when that is one which can be
	// cleaned at any time ("uv's cache (uvx)"), "" otherwise.
	Cache string
	// Temporary is true when Path is in the system's temporary directory.
	Temporary bool
}

// Lasting reports whether Path can be written into another program's
// file: the binary will still be there when that file is read.
func (b Binary) Lasting() bool { return b.Cache == "" && !b.Temporary }

// Refusal says why command cannot use a binary that is not Lasting, and
// what to do instead. when is the moment the path is needed again ("the
// next login").
func (b Binary) Refusal(when, command string) string {
	switch {
	case b.Cache != "":
		return fmt.Sprintf("this flightdeck runs from %s (%s), which may be cleaned before %s; "+
			"install it first (the install command, brew or pip install flightdeck-cli), then run %s "+
			"with that flightdeck. Nothing was written", b.Cache, b.Path, when, command)
	case b.Temporary:
		return fmt.Sprintf("this flightdeck runs from the temporary directory %s, which may be emptied before %s; "+
			"put it somewhere it stays, then run %s with it. Nothing was written", filepath.Dir(b.Path), when, command)
	}
	return ""
}

// homebrewCellar is the part of a Homebrew install's path that names the
// formula's versions: <prefix>/Cellar/flightdeck/<version>/bin/flightdeck.
const homebrewCellar = "/Cellar/flightdeck/"

// Find locates the running binary.
func Find(env Env) (Binary, error) {
	exe, err := env.Executable()
	if err != nil {
		return Binary{}, err
	}
	if exe, err = filepath.Abs(exe); err != nil {
		return Binary{}, err
	}
	if real, err := filepath.EvalSymlinks(exe); err == nil {
		exe = real
	}
	if i := strings.Index(exe, homebrewCellar); i >= 0 {
		opt := filepath.Join(exe[:i], "opt", "flightdeck", "bin", "flightdeck")
		if _, err := os.Stat(opt); err == nil {
			exe = opt
		}
		return Binary{Path: exe, Homebrew: true}, nil
	}
	b := Binary{Path: exe, Cache: ephemeralCache(env, exe)}
	if tmp := resolved(env.TempDir); b.Cache == "" && tmp != "" {
		b.Temporary = within(exe, tmp)
	}
	return b, nil
}

// ephemeralCache names the cache exe runs from when it is one that can
// be cleaned at any time, "" otherwise: uv's (uvx and uv run unpack
// wheels into <cache>/archive-v<n> and build environments in
// <cache>/environments-v<n>, wherever UV_CACHE_DIR puts the cache), that
// of pipx run (.cache in pipx's home, or pipx in the user's cache
// directory, which newer versions use), and go run's builds (a go-build
// directory, under GOTMPDIR when it is set).
func ephemeralCache(env Env, exe string) string {
	for _, part := range strings.Split(filepath.ToSlash(exe), "/") {
		switch {
		case uvBucket(part):
			return "uv's cache (uvx)"
		case strings.HasPrefix(part, "go-build"):
			return "a go run build"
		}
	}
	macCaches := filepath.Join(env.Home, "Library", "Caches")
	uv := []string{filepath.Join(env.Home, ".cache", "uv"), filepath.Join(macCaches, "uv")}
	pipx := []string{
		filepath.Join(env.Home, ".cache", "pipx"), filepath.Join(macCaches, "pipx"),
		filepath.Join(env.Home, ".local", "pipx", ".cache"), filepath.Join(env.Home, ".local", "share", "pipx", ".cache"),
		filepath.Join(env.Home, ".local", "state", "pipx", ".cache"), filepath.Join(env.Home, "Library", "Application Support", "pipx", ".cache"),
		filepath.Join(env.Home, "pipx", ".cache"),
	}
	if dir := env.Getenv("UV_CACHE_DIR"); dir != "" {
		uv = append(uv, dir)
	}
	if dir := env.Getenv("XDG_CACHE_HOME"); dir != "" {
		uv = append(uv, filepath.Join(dir, "uv"))
		pipx = append(pipx, filepath.Join(dir, "pipx"))
	}
	if dir := env.Getenv("PIPX_HOME"); dir != "" {
		pipx = append(pipx, filepath.Join(dir, ".cache"))
	}
	// Windows, where both keep their files in the local profile and pipx
	// names its folder twice, as publisher and as program.
	if dir := env.Getenv("LOCALAPPDATA"); dir != "" {
		uv = append(uv, filepath.Join(dir, "uv", "cache"))
		pipx = append(pipx, filepath.Join(dir, "pipx", "pipx", ".cache"), filepath.Join(dir, "pipx", "pipx", "Cache"))
	}
	for _, dir := range uv {
		if within(exe, resolved(dir)) {
			return "uv's cache (uvx)"
		}
	}
	for _, dir := range pipx {
		if within(exe, resolved(dir)) {
			return "the cache of pipx run"
		}
	}
	return ""
}

// uvBucket reports whether a path component is one of uv's cache buckets
// that hold what uvx runs: archive-v<n> (unpacked wheels) and
// environments-v<n> (the environments built from them).
func uvBucket(part string) bool {
	for _, bucket := range []string{"archive-v", "environments-v"} {
		if v, ok := strings.CutPrefix(part, bucket); ok && v != "" && strings.Trim(v, "0123456789") == "" {
			return true
		}
	}
	return false
}

func resolved(dir string) string {
	if dir == "" {
		return ""
	}
	if real, err := filepath.EvalSymlinks(dir); err == nil {
		return real
	}
	return filepath.Clean(dir)
}

// within reports whether path is dir or under it.
func within(path, dir string) bool {
	rel, err := filepath.Rel(dir, path)
	return err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}
