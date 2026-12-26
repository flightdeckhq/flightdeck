package connect

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

// finder looks up an agent's command on PATH, passing over what is on a
// Windows drive under WSL: a program there runs in Windows and reads the
// Windows home, while connect would write the one here. Claude Code's
// connector does not use it, because `claude` writes its own home.
type finder struct {
	// path is PATH. kernel and mounts are /proc/sys/kernel/osrelease and
	// /proc/mounts, "" where the system has none.
	path, kernel, mounts string
}

// systemFinder is the finder of this machine.
func systemFinder() finder {
	read := func(name string) string {
		data, _ := os.ReadFile(name) // only Linux has them
		return string(data)
	}
	return finder{path: os.Getenv("PATH"), kernel: read("/proc/sys/kernel/osrelease"), mounts: read("/proc/mounts")}
}

// detect finds the command of the connector id: Found with its Path,
// Missing, or Elsewhere.
func (f finder) detect(id, command string) Detection {
	path, windows := f.look(command)
	switch {
	case path != "":
		return Detection{Found: true, Path: path}
	case windows != "":
		return Detection{Elsewhere: fmt.Sprintf("on Windows, at %s; run flightdeck connect %s in Windows PowerShell", printable(windows), id)}
	}
	return Detection{Missing: "no " + command + " command on PATH"}
}

// look returns the path of command, "" when it is not here, and then the
// first one on a Windows drive, "" for none.
func (f finder) look(command string) (path, windows string) {
	if !strings.Contains(strings.ToLower(f.kernel), "microsoft") {
		path, err := exec.LookPath(command)
		if err != nil {
			return "", ""
		}
		return path, ""
	}
	for _, dir := range filepath.SplitList(f.path) {
		// As exec.LookPath, which refuses a program of the current folder.
		if !filepath.IsAbs(dir) {
			continue
		}
		if found, err := exec.LookPath(filepath.Join(dir, command)); err == nil {
			if !f.onWindowsDrive(found) {
				return found, ""
			}
			if windows == "" {
				windows = found
				// A link in a Linux folder: name the program it leads to.
				if real, err := filepath.EvalSymlinks(found); err == nil && !f.onWindowsDrive(dir) {
					windows = real
				}
			}
		}
		if windows != "" || !f.onWindowsDrive(dir) {
			continue
		}
		// What Windows runs by the command's name and Linux does not.
		for _, extension := range []string{".exe", ".cmd"} {
			name := filepath.Join(dir, command+extension)
			if info, err := os.Stat(name); err == nil && !info.IsDir() {
				windows = name
				break
			}
		}
	}
	return "", windows
}

// onWindowsDrive reports whether path, links followed, is on a file system
// WSL mounts from Windows.
func (f finder) onWindowsDrive(path string) bool {
	if real, err := filepath.EvalSymlinks(path); err == nil {
		path = real
	}
	kind, longest := "", -1
	for line := range strings.Lines(f.mounts) {
		fields := strings.Fields(line)
		if len(fields) < 3 {
			continue
		}
		point := unescapeMount.Replace(fields[1])
		// The last of several mounts on one folder is the one seen.
		if len(point) >= longest && (path == point || strings.HasPrefix(path, strings.TrimSuffix(point, "/")+"/")) {
			kind, longest = fields[2], len(point)
		}
	}
	return kind == "9p" || kind == "drvfs" || kind == "virtiofs"
}

// unescapeMount undoes what the kernel writes for a space, a tab, a line
// end and a backslash in /proc/mounts.
var unescapeMount = strings.NewReplacer(`\040`, " ", `\011`, "\t", `\012`, "\n", `\134`, `\`)
