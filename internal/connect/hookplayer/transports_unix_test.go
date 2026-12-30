//go:build !windows

package hookplayer

import (
	"context"
	"encoding/binary"
	"os/exec"
	"slices"
	"strings"
	"testing"
	"unicode/utf16"
)

// markings are the transports with the marks PowerShell puts before a payload
// already in it: no shell here adds one of its own.
func markings(t *testing.T) []marking {
	t.Helper()
	inUTF16 := func(order binary.AppendByteOrder, payload []byte) []byte {
		var b []byte
		for _, unit := range utf16.Encode([]rune(string(payload))) {
			b = order.AppendUint16(b, unit)
		}
		return b
	}
	same := func(payload []byte) []byte { return payload }
	little := func(payload []byte) []byte { return inUTF16(binary.LittleEndian, payload) }
	big := func(payload []byte) []byte { return inUTF16(binary.BigEndian, payload) }
	var all []marking
	for _, tr := range transports(t) {
		for _, m := range []struct {
			name, before string
			encoded      func([]byte) []byte
		}{
			{"no mark", "", same},
			{"a mark", "\ufeff", same},
			{"two marks", "\ufeff\ufeff", same},
			{"UTF-16, little-endian", "\xff\xfe", little},
			{"UTF-16, big-endian", "\xfe\xff", big},
			{"UTF-16 behind a mark in UTF-8", "\ufeff\xff\xfe", little},
		} {
			if strings.Contains(m.name, "UTF-16") && strings.Contains(tr.Name, "here-document") {
				continue // half of its bytes are zero, which no command line can hold
			}
			marked := tr
			marked.Name += ", " + m.name
			marked.command = func(ctx context.Context, line string, payload []byte, scratch string) (*exec.Cmd, error) {
				return tr.command(ctx, line, slices.Concat([]byte(m.before), m.encoded(payload)), scratch)
			}
			all = append(all, marking{marked, []byte(m.before)})
		}
	}
	return all
}
