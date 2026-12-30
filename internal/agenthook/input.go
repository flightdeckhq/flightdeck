package agenthook

import (
	"bytes"
	"encoding/binary"
	"unicode/utf16"
)

// The byte-order marks, as they stand before a text in each encoding.
var (
	markUTF8    = []byte{0xEF, 0xBB, 0xBF}
	markUTF16LE = []byte{0xFF, 0xFE}
	markUTF16BE = []byte{0xFE, 0xFF}
)

// Text returns input as UTF-8 without a byte-order mark, and whether it had
// one. Input without a mark is UTF-8 already and stays as it is.
//
// PowerShell puts the mark of $OutputEncoding before a text it pipes into a
// program, and Windows PowerShell one more, in UTF-8, when the code page of
// its console is 65001: so there can be two, and one in UTF-8 before UTF-16.
func Text(input []byte) (text []byte, marked bool) {
	text = trimMarks(input)
	marked = len(text) < len(input)
	var order binary.ByteOrder
	switch {
	case bytes.HasPrefix(text, markUTF16LE):
		order = binary.LittleEndian
	case bytes.HasPrefix(text, markUTF16BE):
		order = binary.BigEndian
	default:
		return text, marked
	}
	units := make([]uint16, 0, len(text)/2)
	for rest := text[2:]; len(rest) >= 2; rest = rest[2:] {
		units = append(units, order.Uint16(rest))
	}
	return trimMarks([]byte(string(utf16.Decode(units)))), true
}

func trimMarks(b []byte) []byte {
	for bytes.HasPrefix(b, markUTF8) {
		b = b[len(markUTF8):]
	}
	return b
}
