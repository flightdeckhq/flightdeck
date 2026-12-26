package hookplayer

import (
	"os/exec"
	"testing"
)

// markings are what each PowerShell itself puts before a payload, for every
// encoding a program may have it write in and in a console of either code
// page.
func markings(t *testing.T) []marking {
	t.Helper()
	var all []marking
	for _, name := range []string{"powershell", "pwsh"} {
		shell, err := exec.LookPath(name)
		if err != nil {
			if name == "powershell" {
				t.Fatal(err)
			}
			continue
		}
		for _, console := range []struct{ name, page, windowsPowerShell string }{
			{"console 437", oemConsole, ""},
			{"console 65001", utf8Console, "\ufeff"},
		} {
			for _, encoding := range []struct{ name, value, before string }{
				{"UTF-8 without a mark", withoutMark, ""},
				{"UTF-8", withMark, "\ufeff"},
				{"UTF-16, little-endian", "[System.Text.Encoding]::Unicode", "\xff\xfe"},
				{"UTF-16, big-endian", "[System.Text.Encoding]::BigEndianUnicode", "\xfe\xff"},
			} {
				before := encoding.before
				if name == "powershell" {
					before = console.windowsPowerShell + before
				}
				title := name + ", " + console.name + ", " + encoding.name
				all = append(all,
					marking{fromFile(title+", file", shell, console.page, encoding.value, 0), []byte(before)},
					marking{asHereString(title+", here-string", shell, console.page, encoding.value, 0), []byte(before)},
				)
			}
		}
	}
	return all
}
