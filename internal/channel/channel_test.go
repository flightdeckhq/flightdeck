package channel

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

// testEnv is an Env under a home of the test's own, its links resolved
// (macOS keeps temporary files under a link), with the binary at exe.
func testEnv(t *testing.T, vars map[string]string) Env {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return Env{
		Getenv:  func(name string) string { return vars[name] },
		Home:    filepath.Join(root, "home"),
		TempDir: filepath.Join(root, "tmp"),
	}
}

func (e Env) at(exe string) Env {
	e.Executable = func() (string, error) { return exe, nil }
	return e
}

// place writes an empty executable at path.
func place(t *testing.T, path string) string {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, nil, 0o755); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestFind_WhereTheBinaryRunsFrom(t *testing.T) {
	vars := map[string]string{}
	env := testEnv(t, vars)
	other := filepath.Join(filepath.Dir(env.Home), "elsewhere")
	vars["UV_CACHE_DIR"] = filepath.Join(other, "uvc")
	vars["XDG_CACHE_HOME"] = filepath.Join(other, "xdg")
	vars["PIPX_HOME"] = filepath.Join(other, "px")
	vars["LOCALAPPDATA"] = filepath.Join(other, "local")
	const uvx, pipxRun = "uv's cache (uvx)", "the cache of pipx run"
	for _, tc := range []struct {
		name, dir, cache string
		temporary        bool
	}{
		{name: "the installers' directory", dir: filepath.Join(env.Home, ".local", "bin")},
		{name: "pipx install", dir: filepath.Join(env.Home, ".local", "share", "pipx", "venvs", "flightdeck-cli", "bin")},
		{name: "uv tool install", dir: filepath.Join(env.Home, ".local", "share", "uv", "tools", "flightdeck-cli", "bin")},
		{name: "a folder whose name only resembles a cache", dir: filepath.Join(env.Home, "archive-vault", "bin")},
		{name: "uvx, an unpacked wheel", dir: filepath.Join(other, "x", "archive-v0", "abc", "bin"), cache: uvx},
		{name: "uvx, an environment", dir: filepath.Join(other, "x", "environments-v2", "abc", "bin"), cache: uvx},
		{name: "uv's default cache", dir: filepath.Join(env.Home, ".cache", "uv", "x"), cache: uvx},
		{name: "uv's cache on macOS", dir: filepath.Join(env.Home, "Library", "Caches", "uv", "x"), cache: uvx},
		{name: "UV_CACHE_DIR", dir: filepath.Join(other, "uvc", "x"), cache: uvx},
		{name: "uv under XDG_CACHE_HOME", dir: filepath.Join(other, "xdg", "uv", "x"), cache: uvx},
		{name: "uv's cache on Windows", dir: filepath.Join(other, "local", "uv", "cache", "x"), cache: uvx},
		{name: "pipx run", dir: filepath.Join(env.Home, ".local", "share", "pipx", ".cache", "abc", "bin"), cache: pipxRun},
		{name: "pipx run in the user's cache directory", dir: filepath.Join(env.Home, ".cache", "pipx", "abc", "bin"), cache: pipxRun},
		{name: "pipx run under XDG_CACHE_HOME", dir: filepath.Join(other, "xdg", "pipx", "abc", "bin"), cache: pipxRun},
		{name: "pipx run under PIPX_HOME", dir: filepath.Join(other, "px", ".cache", "abc", "bin"), cache: pipxRun},
		{name: "pipx run on Windows", dir: filepath.Join(other, "local", "pipx", "pipx", "Cache", "abc", "Scripts"), cache: pipxRun},
		{name: "go run", dir: filepath.Join(other, "go-build123", "b001", "exe"), cache: "a go run build"},
		{name: "the temporary directory", dir: filepath.Join(env.TempDir, "x"), temporary: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			exe := place(t, filepath.Join(tc.dir, "flightdeck"))
			b, err := Find(env.at(exe))
			want := Binary{Path: exe, Cache: tc.cache, Temporary: tc.temporary}
			if err != nil || b != want {
				t.Fatalf("Find = %+v, %v; want %+v", b, err, want)
			}
			lasting := tc.cache == "" && !tc.temporary
			refusal := b.Refusal("the next session", "flightdeck connect stub")
			if b.Lasting() != lasting || (refusal == "") != lasting {
				t.Fatalf("Lasting = %v with the refusal %q", b.Lasting(), refusal)
			}
			if !lasting && (!strings.Contains(refusal, "before the next session") || !strings.Contains(refusal, "run flightdeck connect stub with") ||
				!strings.HasSuffix(refusal, "Nothing was written")) {
				t.Errorf("the refusal %q names neither the moment nor the command", refusal)
			}
		})
	}
}

func TestFind_FollowsALinkToTheBinary(t *testing.T) {
	env := testEnv(t, nil)
	exe := place(t, filepath.Join(env.Home, "bin", "flightdeck"))
	link := filepath.Join(env.Home, "link")
	if err := os.Symlink(exe, link); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("no right to create a symbolic link: %v", err)
		}
		t.Fatal(err)
	}
	if b, err := Find(env.at(link)); err != nil || b != (Binary{Path: exe}) {
		t.Fatalf("Find = %+v, %v; want %s", b, err, exe)
	}
}

// Homebrew replaces the versioned folder at an upgrade and keeps opt.
func TestFind_OnAHomebrewInstall(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("there is no Homebrew on Windows")
	}
	env := testEnv(t, nil)
	prefix := filepath.Join(env.Home, "brew")
	exe := place(t, filepath.Join(prefix, "Cellar", "flightdeck", "0.11.0", "bin", "flightdeck"))
	if b, err := Find(env.at(exe)); err != nil || b != (Binary{Path: exe, Homebrew: true}) {
		t.Fatalf("without opt: Find = %+v, %v; want the path in the Cellar", b, err)
	}
	opt := place(t, filepath.Join(prefix, "opt", "flightdeck", "bin", "flightdeck"))
	if b, err := Find(env.at(exe)); err != nil || b != (Binary{Path: opt, Homebrew: true}) || !b.Lasting() {
		t.Fatalf("Find = %+v, %v; want %s", b, err, opt)
	}
}

func TestFind_NoExecutable(t *testing.T) {
	env := testEnv(t, nil)
	env.Executable = func() (string, error) { return "", errors.New("boom") }
	if _, err := Find(env); err == nil {
		t.Fatal("no error")
	}
}
