package connect

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

const wslKernel = "6.6.87.2-microsoft-standard-WSL2\n"

// drives is a machine with a Linux folder and a Windows drive, whose name
// has a space.
type drives struct {
	t             *testing.T
	linux, window string
}

func newDrives(t *testing.T) drives {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("WSL is a Linux")
	}
	// macOS has its temporary folder behind a link.
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	d := drives{t, filepath.Join(root, "bin"), filepath.Join(root, "mnt", "my drive")}
	for _, dir := range []string{d.linux, d.window} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return d
}

func (d drives) put(dir, name string, mode os.FileMode) string {
	d.t.Helper()
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, []byte("#!/bin/sh\n"), mode); err != nil {
		d.t.Fatal(err)
	}
	return path
}

// finder has the Windows folder first on PATH, on a drive of that type.
func (d drives) finder(kernel, kind string) finder {
	return finder{
		path:   strings.Join([]string{"", "relative", d.window, d.linux}, string(os.PathListSeparator)),
		kernel: kernel,
		mounts: "/dev/sdd / ext4 rw 0 0\nshort\nC:\\134 " + strings.ReplaceAll(d.window, " ", `\040`) + " " + kind + " rw 0 0\n",
	}
}

func TestLookup_PassesOverAWindowsDrive(t *testing.T) {
	for _, kind := range []string{"9p", "drvfs", "virtiofs"} {
		d := newDrives(t)
		shim := d.put(d.window, "codex", 0o755)
		f := d.finder(wslKernel, kind)
		want := "on Windows, at " + shim + "; run flightdeck connect codex in Windows PowerShell"
		if det := f.detect("codex", "codex"); det != (Detection{Elsewhere: want}) {
			t.Errorf("%s: %+v; want %q", kind, det, want)
		}
		here := d.put(d.linux, "codex", 0o755)
		if det := f.detect("codex", "codex"); det != (Detection{Found: true, Path: here}) {
			t.Errorf("%s, with one here further along PATH: %+v", kind, det)
		}
	}
}

func TestLookup_WhatIsNotOnAWindowsDrive(t *testing.T) {
	d := newDrives(t)
	shim := d.put(d.window, "codex", 0o755)
	if det := d.finder(wslKernel, "ext4").detect("codex", "codex"); det.Path != shim {
		t.Errorf("a Linux disk mounted there: %+v", det)
	}
	// Another Linux has 9p mounts too, a virtual machine's shared folders.
	t.Setenv("PATH", d.window)
	if det := d.finder("6.8.0-90-generic\n", "9p").detect("codex", "codex"); det != (Detection{Found: true, Path: shim}) {
		t.Errorf("not WSL: %+v", det)
	}
	// The last mount on a folder is the one seen, and a name that only
	// begins like the drive's is another folder.
	f := d.finder(wslKernel, "9p")
	f.mounts += "/dev/sde " + strings.ReplaceAll(d.window, " ", `\040`) + " ext4 rw 0 0\n"
	if det := f.detect("codex", "codex"); det.Path != shim {
		t.Errorf("mounted over: %+v", det)
	}
	beside := d.window + "s"
	if err := os.Mkdir(beside, 0o755); err != nil {
		t.Fatal(err)
	}
	f = d.finder(wslKernel, "9p")
	f.path = beside
	if path := d.put(beside, "codex", 0o755); f.detect("codex", "codex").Path != path {
		t.Errorf("beside the drive: %+v", f.detect("codex", "codex"))
	}
}

func TestLookup_LinksAreFollowed(t *testing.T) {
	d := newDrives(t)
	real := d.put(d.window, "real", 0o755)
	link := filepath.Join(d.linux, "codex")
	if err := os.Symlink(real, link); err != nil {
		t.Fatal(err)
	}
	if det := d.finder(wslKernel, "9p").detect("codex", "codex"); det.Found || !strings.HasPrefix(det.Elsewhere, "on Windows, at "+real+";") {
		t.Errorf("a link here to a program there: %+v", det)
	}
}

// A program Linux does not run by the agent's name is on Windows all the
// same: Codex's own installer puts codex.exe there.
func TestLookup_AWindowsProgramByItsExtension(t *testing.T) {
	for _, name := range []string{"codex.exe", "codex.cmd"} {
		d := newDrives(t)
		f := d.finder(wslKernel, "9p")
		d.put(d.linux, name, 0o755)
		if det := f.detect("codex", "codex"); det != (Detection{Missing: "no codex command on PATH"}) {
			t.Errorf("%s in a Linux folder: %+v", name, det)
		}
		path := d.put(d.window, name, 0o644)
		if det := f.detect("codex", "codex"); !strings.HasPrefix(det.Elsewhere, "on Windows, at "+path+";") {
			t.Errorf("%s: %+v", name, det)
		}
	}
}

// The command says where the agent is, not to install it, and a remove
// does not need the agent.
func TestMain_AnAgentOnAWindowsDrive(t *testing.T) {
	codex, _, _, _, _ := fiveAgents()
	codex.det = Detection{Elsewhere: "on Windows, at /mnt/c/npm/codex; run flightdeck connect codex in Windows PowerShell"}
	codex.connectErr = codex.det.notFound()
	r := runRegistry(t, Registry{codex}, "codex")
	want := "flightdeck connect codex: Codex CLI is on Windows, at /mnt/c/npm/codex; run flightdeck connect codex in Windows PowerShell\n"
	if r.code != ExitNotFound || r.stdout != "" || r.stderr != want {
		t.Errorf("%+v; want exit 3 and %q", r, want)
	}
	codex.connectErr = Detection{Missing: "no codex command on PATH"}.notFound()
	r = runRegistry(t, Registry{codex}, "codex")
	want = "flightdeck connect codex: Codex CLI is not on this machine (no codex command on PATH); install it, then run flightdeck connect codex again\n"
	if r.code != ExitNotFound || r.stderr != want {
		t.Errorf("%+v; want exit 3 and %q", r, want)
	}
	codex.remove = Plan{Unchanged: "Codex CLI is not connected; nothing changed."}
	if r = runRegistry(t, Registry{codex}, "codex", "--remove", "--yes"); r.code != ExitOK {
		t.Errorf("--remove: %+v", r)
	}
}

// This machine's own tables are read: whatever system it is, a program on
// PATH is found.
func TestLookup_ThisMachine(t *testing.T) {
	dir := t.TempDir()
	name := "flightdeck-lookup-test"
	file := name
	if runtime.GOOS == "windows" {
		file += ".cmd"
	}
	if err := os.WriteFile(filepath.Join(dir, file), []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	if det := systemFinder().detect("codex", name); !det.Found || !strings.EqualFold(det.Path, filepath.Join(dir, file)) {
		t.Errorf("%+v", det)
	}
}
