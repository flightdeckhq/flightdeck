package connect

import (
	"strings"
	"testing"
)

func TestDecodeText(t *testing.T) {
	token := "ftd_0123456789abcdef0123456789abcdef"
	utf16le := []byte{0xFF, 0xFE}
	for _, r := range token + "\r\n" {
		utf16le = append(utf16le, byte(r), 0)
	}
	utf16be := []byte{0xFE, 0xFF}
	for _, r := range token {
		utf16be = append(utf16be, 0, byte(r))
	}
	for name, data := range map[string][]byte{
		"UTF-8":                      []byte(token + "\n"),
		"UTF-8 with a mark":          append([]byte{0xEF, 0xBB, 0xBF}, token...),
		"UTF-16 LE (PowerShell 5.1)": utf16le,
		"UTF-16 BE":                  utf16be,
	} {
		if got := strings.TrimSpace(decodeText(data)); got != token {
			t.Errorf("%s: decodeText = %q; want the token", name, got)
		}
	}
}
