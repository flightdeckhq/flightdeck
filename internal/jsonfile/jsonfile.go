// Package jsonfile edits one JSON settings file that belongs to somebody
// else: a coding agent's settings, which the user and other tools write
// too. Comments, order, indentation and every value not edited stay as
// they are, and the file is replaced whole or not at all.
package jsonfile

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"

	"github.com/tailscale/hujson"
)

const (
	// maxSize bounds the file read. Agents' settings are a few kilobytes.
	maxSize = 1 << 20

	// maxBrackets bounds the opening brackets of a file, and so its nesting.
	// The parser recurses once per level with no limit of its own, about
	// 900 bytes of stack each, and Go ends the process at 1 GB: a file of
	// maxSize could get there. This many need less than a tenth of it, and
	// no settings file comes near.
	maxBrackets = 100_000

	// newFileMode is the mode of a file that did not exist: it may hold a
	// token, and only its owner's agent reads it.
	newFileMode fs.FileMode = 0o600

	// othersMode is the permission bits of everybody but the owner.
	othersMode fs.FileMode = 0o077

	// maxLinks bounds a chain of symbolic links, as Linux does.
	maxLinks = 40
)

// ErrChanged is returned by Save and Remove when the file is no longer
// the one Open read. Nothing was written.
var ErrChanged = errors.New("it changed while it was being edited, so nothing was written: run the command again")

// rename is os.Rename, replaced by the test of a crash before it.
var rename = os.Rename

// File is a settings file read by Open. Edits change it in memory; Save
// writes them. It is not safe for concurrent use.
type File struct {
	path    string // as asked for; messages name it
	target  string // path with symbolic links followed; what is written
	exists  bool
	data    []byte // the bytes on disk
	mode    fs.FileMode
	doc     hujson.Value
	created [][]string
}

// Open reads the file. One that does not exist is an empty object that
// Save creates. One that does not parse, or is not an object, is an error
// that names it.
func Open(path string) (*File, error) {
	f := &File{path: path, mode: newFileMode}
	var err error
	if f.target, err = resolve(path); err != nil {
		return nil, fmt.Errorf("read %s: %w", path, err)
	}
	if f.data, f.mode, f.exists, err = read(f.target); err != nil {
		return nil, fmt.Errorf("read %s: %w", path, err)
	}
	text := f.data
	if !f.exists {
		text = []byte("{}\n")
	}
	if bytes.Count(text, []byte("["))+bytes.Count(text, []byte("{")) > maxBrackets {
		return nil, fmt.Errorf("%s has too many objects and lists for a settings file, so it is left as it is", path)
	}
	if f.doc, err = hujson.Parse(text); err != nil {
		return nil, fmt.Errorf("%s is not valid JSON, so it is left as it is: %s", path, parseMessage(err))
	}
	if _, ok := f.doc.Value.(*hujson.Object); !ok {
		return nil, fmt.Errorf("%s does not hold a JSON object, so it is left as it is", path)
	}
	return f, nil
}

// parseMessage is the parser's error without the text it quotes from the
// file: a string with a bad escape in it may be a token.
func parseMessage(err error) string {
	const literal = "invalid literal"
	msg := strings.TrimPrefix(err.Error(), "hujson: ")
	if i := strings.Index(msg, literal); i >= 0 {
		msg = msg[:i+len(literal)]
	}
	return msg
}

// Exists reports whether the file is on disk.
func (f *File) Exists() bool { return f.exists }

// Target is the file that is written: the path given to Open with its
// symbolic links followed.
func (f *File) Target() string { return f.target }

// Get decodes the value at the keys, outermost first, into dst and
// reports whether there is one. No keys means the whole file.
func (f *File) Get(dst any, keys ...string) (bool, error) {
	v, err := f.find(keys)
	if v == nil || err != nil {
		return false, err
	}
	if err := json.Unmarshal(standard(*v), dst); err != nil {
		return false, fmt.Errorf("%s: read %s: %w", f.path, name(keys), err)
	}
	return true, nil
}

// Set gives the key the value, creating the objects around it that are
// missing. A new key goes last in its object. The value is encoded as
// encoding/json does, without escaping <, > and &.
func (f *File) Set(value any, keys ...string) error {
	if len(keys) == 0 {
		return fmt.Errorf("%s: no key to set", f.path)
	}
	text, err := encode(value)
	if err != nil {
		return fmt.Errorf("%s: set %s: %w", f.path, name(keys), err)
	}
	old, err := f.find(keys)
	if err != nil {
		return err
	}
	if old != nil && equal(standard(*old), text) {
		return nil
	}
	parent, at, err := f.ensure(keys[:len(keys)-1], '{')
	if err != nil {
		return err
	}
	if old == nil {
		return at.add(parent, keys[len(keys)-1], text)
	}
	v, err := at.within(parent).render(text)
	if err != nil {
		return err
	}
	old.Value = v
	return nil
}

// Append adds the value as the last element of the list at the keys,
// creating the list and the objects around it when they are missing.
func (f *File) Append(value any, keys ...string) error {
	if len(keys) == 0 {
		return fmt.Errorf("%s: no list to add to", f.path)
	}
	text, err := encode(value)
	if err != nil {
		return fmt.Errorf("%s: add to %s: %w", f.path, name(keys), err)
	}
	list, at, err := f.ensure(keys, '[')
	if err != nil {
		return err
	}
	return at.add(list, "", text)
}

// Delete takes the key out and reports whether it was there. The comments
// around it stay, one between the value and its comma included; those
// between the key and the value and inside the value go with it.
func (f *File) Delete(keys ...string) (bool, error) {
	if len(keys) == 0 {
		return false, fmt.Errorf("%s: no key to delete", f.path)
	}
	v, err := f.find(keys)
	if v == nil || err != nil {
		return false, err
	}
	parent, err := f.find(keys[:len(keys)-1])
	if err != nil {
		return false, err
	}
	c := composite{parent.Value}
	for i := range c.len() {
		if c.value(i) == v {
			c.remove(i)
			break
		}
	}
	return true, nil
}

// DeleteFunc takes out the elements of the list at the keys for which
// match returns true, given as plain JSON, and returns how many. A list
// that is not there has none.
func (f *File) DeleteFunc(match func(json.RawMessage) bool, keys ...string) (int, error) {
	v, err := f.find(keys)
	if v == nil || err != nil {
		return 0, err
	}
	if v.Value.Kind() != '[' {
		return 0, f.wrongKind(keys, '[')
	}
	c := composite{v.Value}
	n := 0
	for i := c.len() - 1; i >= 0; i-- {
		if match(standard(*c.value(i))) {
			c.remove(i)
			n++
		}
	}
	return n, nil
}

// Created returns the keys of the objects and lists that Set and Append
// had to create since Open, outer ones first. A caller that means to undo
// its edit later saves them for Prune.
func (f *File) Created() [][]string { return f.created }

// Prune takes out those of the objects and lists, as Created returned
// them, that are empty: no entry and no comment inside.
func (f *File) Prune(created [][]string) error {
	for i := len(created) - 1; i >= 0; i-- {
		v, err := f.find(created[i])
		if err != nil {
			return err
		}
		if v == nil || (v.Value.Kind() != '{' && v.Value.Kind() != '[') {
			continue
		}
		if c := (composite{v.Value}); c.len() > 0 || hasComment(*c.after()) {
			continue
		}
		if _, err := f.Delete(created[i]...); err != nil {
			return err
		}
	}
	return nil
}

// Changed reports whether Save has an edit to write.
func (f *File) Changed() bool {
	return !f.exists || !bytes.Equal(f.doc.Pack(), f.data)
}

// Save writes the edits, through a temporary file renamed over the old
// one. The file keeps its permissions; private takes them from everybody
// but the owner, for a file that now holds a token. With nothing to
// change it writes nothing. The folder must exist.
func (f *File) Save(private bool) error {
	mode := f.mode
	// Windows has no such bits: every file reads as 0666, and the profile
	// folder's access list keeps other users out.
	if private && runtime.GOOS != "windows" {
		mode &^= othersMode
	}
	if !f.Changed() && mode == f.mode {
		return nil
	}
	data := f.doc.Pack()
	if err := f.verify(data); err != nil {
		return err
	}
	if err := f.replace(data, mode); err != nil {
		return fmt.Errorf("write %s: %w", f.path, err)
	}
	f.data, f.mode, f.exists = data, mode, true
	return nil
}

// Remove deletes the file, for a caller that created it. Edits not saved
// are lost.
func (f *File) Remove() error {
	if !f.exists {
		return nil
	}
	if err := f.unchanged(); err != nil {
		return fmt.Errorf("delete %s: %w", f.path, err)
	}
	if err := os.Remove(f.target); err != nil {
		return fmt.Errorf("delete %s: %w", f.path, err)
	}
	f.data, f.mode, f.exists = nil, newFileMode, false
	return nil
}

// verify parses what is about to be written and compares it with the
// document in memory without its comments, so that a fault in the edit
// can refuse a write and never damage a file.
func (f *File) verify(data []byte) error {
	got, err := hujson.Parse(data)
	if err != nil || !bytes.Equal(standard(got), standard(f.doc)) {
		return fmt.Errorf("%s cannot be edited safely, so it is left as it is", f.path)
	}
	return nil
}

func (f *File) replace(data []byte, mode fs.FileMode) error {
	// CreateTemp makes the file 0600.
	tmp, err := os.CreateTemp(filepath.Dir(f.target), "."+filepath.Base(f.target)+".*.tmp")
	if err != nil {
		return err
	}
	_, err = tmp.Write(data)
	if err == nil {
		// Without it a power cut after the rename can leave an empty file.
		err = tmp.Sync()
	}
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Chmod(tmp.Name(), mode)
	}
	if err == nil {
		// Last, so that the time in which a change goes unseen is short.
		err = f.unchanged()
	}
	if err == nil {
		err = rename(tmp.Name(), f.target)
	}
	if err != nil {
		_ = os.Remove(tmp.Name())
	}
	return err
}

// unchanged returns ErrChanged when the path no longer leads to the bytes
// Open read.
func (f *File) unchanged() error {
	target, err := resolve(f.path)
	if err != nil {
		return err
	}
	data, _, exists, err := read(target)
	if err != nil {
		return err
	}
	if target != f.target || exists != f.exists || !bytes.Equal(data, f.data) {
		return ErrChanged
	}
	return nil
}

// resolve follows the symbolic links of path. Unlike EvalSymlinks it
// accepts a link to a file that does not exist yet.
func resolve(path string) (string, error) {
	path, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	for range maxLinks {
		dir, err := filepath.EvalSymlinks(filepath.Dir(path))
		if errors.Is(err, fs.ErrNotExist) {
			return path, nil
		}
		if err != nil {
			return "", err
		}
		path = filepath.Join(dir, filepath.Base(path))
		info, err := os.Lstat(path)
		if errors.Is(err, fs.ErrNotExist) {
			return path, nil
		}
		if err != nil {
			return "", err
		}
		if info.Mode()&fs.ModeSymlink == 0 {
			return path, nil
		}
		link, err := os.Readlink(path)
		if err != nil {
			return "", err
		}
		if !filepath.IsAbs(link) {
			link = filepath.Join(dir, link)
		}
		path = link
	}
	return "", errors.New("too many symbolic links")
}

// read returns the bytes and permissions of the file and whether it exists.
func read(path string) ([]byte, fs.FileMode, bool, error) {
	info, err := os.Stat(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, newFileMode, false, nil
	}
	if err != nil {
		return nil, 0, false, err
	}
	if !info.Mode().IsRegular() {
		return nil, 0, false, errors.New("not a regular file")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, 0, false, err
	}
	defer func() { _ = file.Close() }()
	data, err := io.ReadAll(io.LimitReader(file, maxSize+1))
	if err != nil {
		return nil, 0, false, err
	}
	if len(data) > maxSize {
		return nil, 0, false, fmt.Errorf("larger than %d bytes, too large for a settings file", maxSize)
	}
	return data, info.Mode().Perm(), true, nil
}

// find returns the value at the keys, nil when there is none.
func (f *File) find(keys []string) (*hujson.Value, error) {
	v := &f.doc
	for i, key := range keys {
		obj, ok := v.Value.(*hujson.Object)
		if !ok {
			return nil, f.wrongKind(keys[:i], '{')
		}
		v = nil
		for j := range obj.Members {
			m := &obj.Members[j]
			if m.Name.Value.(hujson.Literal).String() != key {
				continue
			}
			if v != nil {
				return nil, fmt.Errorf("%s has %s twice, so it is left as it is: delete one of them first", f.path, name(keys[:i+1]))
			}
			v = &m.Value
		}
		if v == nil {
			return nil, nil
		}
	}
	return v, nil
}

// ensure returns the object ('{') or list ('[') at the keys and how its
// surroundings are laid out, creating it and the objects around it when
// they are missing.
func (f *File) ensure(keys []string, kind hujson.Kind) (composite, layout, error) {
	// The whole path first, so that an error leaves nothing half made.
	v, err := f.find(keys)
	if err != nil {
		return composite{}, layout{}, err
	}
	if v != nil && v.Value.Kind() != kind {
		return composite{}, layout{}, f.wrongKind(keys, kind)
	}
	at := newLayout(f.doc)
	c := composite{f.doc.Value}
	for i := range keys {
		v, err := f.find(keys[:i+1])
		if err != nil {
			return composite{}, layout{}, err
		}
		if v == nil {
			empty := []byte("{}")
			if i == len(keys)-1 && kind == '[' {
				empty = []byte("[]")
			}
			if err := at.add(c, keys[i], empty); err != nil {
				return composite{}, layout{}, err
			}
			f.created = append(f.created, append([]string(nil), keys[:i+1]...))
			v = c.value(c.len() - 1)
		}
		at = at.within(c)
		c = composite{v.Value}
	}
	return c, at, nil
}

func (f *File) wrongKind(keys []string, want hujson.Kind) error {
	what := "a JSON object"
	if want == '[' {
		what = "a list"
	}
	return fmt.Errorf("%s: %s is not %s, so the file is left as it is", f.path, name(keys), what)
}

// name is the keys as messages show them.
func name(keys []string) string {
	if len(keys) == 0 {
		return "the file"
	}
	return `"` + strings.Join(keys, ".") + `"`
}

// encode is json.Marshal without the escaping of <, > and & that is meant
// for HTML: a command line with 2>/dev/null stays readable.
func encode(value any) ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(value); err != nil {
		return nil, err
	}
	return bytes.TrimSpace(buf.Bytes()), nil
}

// standard is the value as compact JSON without comments.
func standard(v hujson.Value) []byte {
	v = v.Clone()
	v.Minimize()
	return v.Pack()
}

// equal reports whether two JSON texts hold the same value, whatever the
// order of the keys in their objects.
func equal(a, b []byte) bool {
	x, errX := decode(a)
	y, errY := decode(b)
	return errX == nil && errY == nil && reflect.DeepEqual(x, y)
}

func decode(text []byte) (v any, err error) {
	dec := json.NewDecoder(bytes.NewReader(text))
	dec.UseNumber() // a float64 would call two large integers equal
	err = dec.Decode(&v)
	return v, err
}
