package jsonfile

import (
	"bytes"
	"encoding/json"

	"github.com/tailscale/hujson"
)

// defaultIndent is one level of indentation in a file that shows none of
// its own.
const defaultIndent = "  "

// composite is an object or a list, with one set of methods for both. The
// parser keeps white space and comments in "extras": before(i) is the text
// between the comma or bracket in front of entry i and the entry, after()
// the text between the last entry (or its trailing comma) and the closing
// bracket.
type composite struct{ v hujson.ValueTrimmed }

func (c composite) len() int {
	if obj, ok := c.v.(*hujson.Object); ok {
		return len(obj.Members)
	}
	return len(c.v.(*hujson.Array).Elements)
}

func (c composite) value(i int) *hujson.Value {
	if obj, ok := c.v.(*hujson.Object); ok {
		return &obj.Members[i].Value
	}
	return &c.v.(*hujson.Array).Elements[i]
}

func (c composite) before(i int) *hujson.Extra {
	if i == c.len() {
		return c.after()
	}
	if obj, ok := c.v.(*hujson.Object); ok {
		return &obj.Members[i].Name.BeforeExtra
	}
	return &c.v.(*hujson.Array).Elements[i].BeforeExtra
}

func (c composite) after() *hujson.Extra {
	if obj, ok := c.v.(*hujson.Object); ok {
		return &obj.AfterExtra
	}
	return &c.v.(*hujson.Array).AfterExtra
}

// trailingComma reports whether a comma follows the last entry. The parser
// marks it by an extra after that entry that is not nil, even when empty.
func (c composite) trailingComma() bool {
	return c.len() > 0 && c.value(c.len()-1).AfterExtra != nil
}

// remove takes entry i out. Every comment in front of it, between it and
// its comma or after the comma stays, on a line of its own when it shared
// the entry's.
func (c composite) remove(i int) {
	last := i == c.len()-1
	trailing := c.trailingComma()
	lead, next := *c.before(i), *c.before(i + 1)
	if tail := c.value(i).AfterExtra; hasComment(tail) {
		if bytes.IndexByte(leadingSpace(next), '\n') >= 0 {
			// That line break ends a line comment too.
			tail = tail[:commentsEnd(tail)]
		}
		next = join(tail, next)
	}

	var joined []byte
	switch {
	case !last && !hasComment(lead) && !hasComment(next):
		joined = lead
	case bytes.IndexByte(leadingSpace(next), '\n') >= 0 || (last && !hasComment(lead) && !hasComment(next)):
		joined = join(lead[:commentsEnd(lead)], next)
	default:
		joined = join(lead, next[len(leadingSpace(next)):])
	}
	*c.before(i + 1) = joined

	if obj, ok := c.v.(*hujson.Object); ok {
		obj.Members = append(obj.Members[:i], obj.Members[i+1:]...)
	} else {
		arr := c.v.(*hujson.Array)
		arr.Elements = append(arr.Elements[:i], arr.Elements[i+1:]...)
	}

	if c.len() == 0 {
		if !hasComment(*c.after()) {
			*c.after() = nil
		}
		return
	}
	if !last {
		return
	}
	// The entry before it is the last one now: a comma follows it only
	// when one followed the entry taken out.
	switch v := c.value(c.len() - 1); {
	case trailing && v.AfterExtra == nil:
		v.AfterExtra = hujson.Extra{}
	case !trailing && v.AfterExtra != nil:
		*c.after() = join(v.AfterExtra, *c.after())
		v.AfterExtra = nil
	}
}

// layout is how the text around an object or a list is written.
type layout struct {
	newline string // "\n" or "\r\n"
	unit    string // one level of indentation
	indent  string // of the line the object or list starts on
	lines   bool   // whether entries go on lines of their own
	colon   string // the space after a key's colon, on one line
}

func newLayout(doc hujson.Value) layout {
	at := layout{newline: "\n", unit: defaultIndent, lines: true, colon: " "}
	if bytes.Contains(doc.Pack(), []byte("\r\n")) {
		at.newline = "\r\n"
	}
	root := composite{doc.Value}
	if root.len() > 0 {
		at.lines = onLines(root)
		at.colon = colon(root.v.(*hujson.Object))
		if in, ok := entryIndent(root); ok && in != "" {
			at.unit = in
		}
	}
	return at
}

// within is the layout for an entry of c.
func (at layout) within(c composite) layout {
	if c.len() > 0 {
		at.lines = onLines(c)
		if obj, ok := c.v.(*hujson.Object); ok {
			at.colon = colon(obj)
		}
	} else if after := *c.after(); bytes.IndexByte(after[commentsEnd(after):], '\n') >= 0 {
		// The closing bracket is on a line of its own. After a line comment
		// it has to be, and so does an entry.
		at.lines = true
	}
	if !at.lines {
		return at
	}
	if in, ok := entryIndent(c); ok {
		at.indent = in
	} else {
		at.indent += at.unit
	}
	return at
}

// add puts an entry last in c, which at describes. key is ignored for a
// list. The comments in front of the closing bracket stay where they are,
// in front of the new entry.
func (at layout) add(c composite, key string, text []byte) error {
	entry := at.within(c)
	body, err := entry.render(text)
	if err != nil {
		return err
	}
	after := *c.after()
	cut := commentsEnd(after)
	space := after[cut:]

	separator := " "
	if entry.lines {
		separator = at.newline + entry.indent
		if c.len() == 0 && bytes.IndexByte(space, '\n') < 0 {
			space = []byte(at.newline + at.indent)
		}
	} else if c.len() == 0 {
		separator = ""
	}
	v := hujson.Value{Value: body}
	if c.trailingComma() {
		v.AfterExtra = hujson.Extra{}
	}
	before := join(after[:cut], []byte(separator))
	*c.after() = join(space)
	if obj, ok := c.v.(*hujson.Object); ok {
		n := hujson.Value{BeforeExtra: before, Value: hujson.String(key)}
		v.BeforeExtra = hujson.Extra(entry.colon)
		if entry.lines {
			v.BeforeExtra = hujson.Extra(" ")
		}
		obj.Members = append(obj.Members, hujson.ObjectMember{Name: n, Value: v})
		return nil
	}
	v.BeforeExtra = before
	arr := c.v.(*hujson.Array)
	arr.Elements = append(arr.Elements, v)
	return nil
}

// render lays the JSON text out as an entry at this layout.
func (at layout) render(text []byte) (hujson.ValueTrimmed, error) {
	if at.lines {
		var buf bytes.Buffer
		if err := json.Indent(&buf, text, at.indent, at.unit); err != nil {
			return nil, err
		}
		// A JSON string holds no raw line break, so these are all layout.
		text = bytes.ReplaceAll(buf.Bytes(), []byte("\n"), []byte(at.newline))
	}
	v, err := hujson.Parse(text)
	return v.Value, err
}

// onLines reports whether c, which is not empty, is written over several
// lines.
func onLines(c composite) bool {
	_, ok := entryIndent(c)
	return ok || bytes.IndexByte(*c.after(), '\n') >= 0
}

// entryIndent is the indentation of the last entry of c that starts a
// line, and whether there is one.
func entryIndent(c composite) (string, bool) {
	for i := c.len() - 1; i >= 0; i-- {
		extra := *c.before(i)
		if nl := bytes.LastIndexByte(extra, '\n'); nl >= 0 {
			return string(leadingSpace(extra[nl+1:])), true
		}
	}
	return "", false
}

// colon is the space the object, which is not empty, writes after a colon.
func colon(obj *hujson.Object) string {
	if len(obj.Members[len(obj.Members)-1].Value.BeforeExtra) > 0 {
		return " "
	}
	return ""
}

func leadingSpace(extra []byte) []byte {
	return extra[:len(extra)-len(bytes.TrimLeft(extra, " \t\r\n"))]
}

func hasComment(extra []byte) bool { return commentsEnd(extra) > 0 }

// commentsEnd is the offset just past the last comment of an extra, 0 when
// it has none. The line break that ends a line comment is not part of it.
func commentsEnd(extra []byte) int {
	end, n := 0, 0
	for {
		n += len(leadingSpace(extra[n:]))
		rest := extra[n:]
		switch {
		case bytes.HasPrefix(rest, []byte("//")):
			i := bytes.IndexByte(rest, '\n')
			if i < 0 {
				return len(extra)
			}
			end = n + len(bytes.TrimSuffix(rest[:i], []byte("\r")))
			n += i
		case bytes.HasPrefix(rest, []byte("/*")):
			i := bytes.Index(rest[2:], []byte("*/"))
			if i < 0 {
				return len(extra)
			}
			n += 2 + i + 2
			end = n
		default:
			return end
		}
	}
}

// join concatenates into new memory: extras are slices of the file read.
func join(parts ...[]byte) []byte { return bytes.Join(parts, nil) }
