package agenthook

import (
	"context"
	"encoding/binary"
	"testing"
	"unicode/utf16"
)

// mark is the byte-order mark as a character, which each encoding writes in
// its own way.
const mark = "\ufeff"

func inUTF16(order binary.AppendByteOrder, text string) string {
	var b []byte
	for _, unit := range utf16.Encode([]rune(text)) {
		b = order.AppendUint16(b, unit)
	}
	return string(b)
}

// Every mark PowerShell was seen to put before a payload goes, and what it
// says about the encoding is followed.
func TestText(t *testing.T) {
	little, big := binary.LittleEndian, binary.BigEndian
	const text = `{"prompt":"café 日本 🙂"}` + "\r\n"
	for name, c := range map[string]struct {
		input, want string
		marked      bool
	}{
		"no mark":                       {text, text, false},
		"a mark":                        {mark + text, text, true},
		"two marks":                     {mark + mark + text, text, true},
		"UTF-16, little-endian":         {inUTF16(little, mark+text), text, true},
		"UTF-16, big-endian":            {inUTF16(big, mark+text), text, true},
		"UTF-16 behind a mark in UTF-8": {mark + inUTF16(little, mark+text), text, true},
		"UTF-16 with two marks":         {inUTF16(big, mark+mark+text), text, true},
		"a byte too many in UTF-16":     {inUTF16(little, mark+"{}") + "\n", "{}", true},
		"half of a character in UTF-16": {inUTF16(little, mark+"a") + "\x3d\xd8", "a\ufffd", true},
		// The same number of bytes in both encodings, with the mark.
		"as long in UTF-16":      {inUTF16(little, mark+"日本"), "日本", true},
		"a mark inside the text": {`{"a":"` + mark + `"}`, `{"a":"` + mark + `"}`, false},
		"nothing":                {"", "", false},
		"only marks":             {mark + mark, "", true},
		"only a mark in UTF-16":  {"\xfe\xff", "", true},
		"half a mark":            {"\xef\xbb", "\xef\xbb", false},
		"no text":                {"\x00\xff", "\x00\xff", false},
	} {
		if got, marked := Text([]byte(c.input)); string(got) != c.want || marked != c.marked {
			t.Errorf("%s: %q, %t, want %q, %t", name, got, marked, c.want, c.marked)
		}
	}
}

// The runner finds the event in a payload behind marks, and its handler gets
// the payload without them.
func TestAHandlerNeverSeesAMark(t *testing.T) {
	h := newHookTest(t, "http://127.0.0.1:9")
	const payload = `{"hook_event_name":"Stop","text":"é"}`
	for name, input := range map[string]string{
		"no mark":   payload,
		"a mark":    mark + payload,
		"two marks": mark + mark + payload,
		"UTF-16":    mark + inUTF16(binary.LittleEndian, mark+payload),
	} {
		var event, got string
		out := h.main(Agent{ID: "codex", Handle: func(_ context.Context, r *Run) []byte {
			event, got = r.Event, string(r.Input)
			return []byte("answered")
		}}, input, "codex", ConfigFlag, h.place.File)
		if out != "answered" || event != "Stop" || got != payload {
			t.Errorf("%s: the handler of %q got %q, and the answer is %q", name, event, got, out)
		}
	}
}
