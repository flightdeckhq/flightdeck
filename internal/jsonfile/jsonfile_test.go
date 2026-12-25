package jsonfile

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/tailscale/hujson"
)

// crashEnv makes the test binary open the file it names, edit it and die
// where Save would rename.
const crashEnv = "JSONFILE_TEST_CRASH"

const crashStatus = 7

func TestMain(m *testing.M) {
	if path := os.Getenv(crashEnv); path != "" {
		rename = func(string, string) error {
			os.Exit(crashStatus)
			return nil
		}
		f, err := Open(path)
		if err == nil {
			err = f.Set("new", "key")
		}
		if err == nil {
			err = f.Save(true)
		}
		panic(err)
	}
	os.Exit(m.Run())
}

func write(t *testing.T, text string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "settings.json")
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func open(t *testing.T, path string) *File {
	t.Helper()
	f, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	return f
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func content(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	must(t, err)
	return string(data)
}

func wantContent(t *testing.T, path, want string) {
	t.Helper()
	if got := content(t, path); got != want {
		t.Errorf("the file is\n%s\nwant\n%s", got, want)
	}
}

// onlyFile fails when anything but the file is in its folder: a temporary
// file left behind may hold a token.
func onlyFile(t *testing.T, path string) {
	t.Helper()
	entries, err := os.ReadDir(filepath.Dir(path))
	must(t, err)
	if len(entries) != 1 || entries[0].Name() != filepath.Base(path) {
		t.Errorf("the folder holds %v, want only %s", entries, filepath.Base(path))
	}
}

func isOurs(e json.RawMessage) bool { return strings.Contains(string(e), "agent-hook") }

func set(value any, keys ...string) func(*testing.T, *File) {
	return func(t *testing.T, f *File) { t.Helper(); must(t, f.Set(value, keys...)) }
}

func add(value any, keys ...string) func(*testing.T, *File) {
	return func(t *testing.T, f *File) { t.Helper(); must(t, f.Append(value, keys...)) }
}

func del(keys ...string) func(*testing.T, *File) {
	return func(t *testing.T, f *File) {
		t.Helper()
		found, err := f.Delete(keys...)
		must(t, err)
		if !found {
			t.Errorf("Delete(%q) found nothing", keys)
		}
	}
}

func delOurs(keys ...string) func(*testing.T, *File) {
	return func(t *testing.T, f *File) {
		t.Helper()
		n, err := f.DeleteFunc(isOurs, keys...)
		must(t, err)
		if n != 1 {
			t.Errorf("DeleteFunc(%q) took out %d elements, want 1", keys, n)
		}
	}
}

func TestEdits(t *testing.T) {
	type hook struct {
		Command string `json:"command"`
	}
	ours := hook{"'/opt/flight deck' agent-hook cursor 2>/dev/null && echo '<{}>'"}
	for _, tt := range []struct {
		name         string
		before, want string
		edit         func(*testing.T, *File)
	}{
		{
			"a new key goes last, and comments, order and spacing stay",
			`// my settings
{
  "theme":   "dark", // easier on the eyes
  /* models */
  "model": {"name": "pro", "big": 12345678901234567890, "x": 1.50},

  "vim": true // about vim
  // "old": 1
}
// the end`,
			`// my settings
{
  "theme":   "dark", // easier on the eyes
  /* models */
  "model": {"name": "pro", "big": 12345678901234567890, "x": 1.50},

  "vim": true, // about vim
  // "old": 1
  "telemetry": {
    "enabled": true
  }
}
// the end`,
			set(true, "telemetry", "enabled"),
		},
		{
			"a value is replaced in place",
			"{\n  \"a\" /* n */ : /* v */ 1 /* c */, // one\n  \"b\": 2\n}\n",
			"{\n  \"a\" /* n */ : /* v */ {\n    \"x\": []\n  } /* c */, // one\n  \"b\": 2\n}\n",
			set(map[string]any{"x": []int{}}, "a"),
		},
		{
			"an equal value changes nothing, the order of its keys and its comments included",
			"{ \"a\": {\"y\": [1, 2,], /* why */ \"x\": \"\\u0041\"} }",
			"{ \"a\": {\"y\": [1, 2,], /* why */ \"x\": \"\\u0041\"} }",
			set(map[string]any{"x": "A", "y": []int{1, 2}}, "a"),
		},
		{
			"large integers are not rounded into being equal",
			`{"a": 9007199254740993}`,
			`{"a": 9007199254740992}`,
			set(json.RawMessage("9007199254740992"), "a"),
		},
		{
			"a trailing comma stays a trailing comma",
			"{\n  \"a\": [\n    1,\n  ], // list\n}\n",
			"{\n  \"a\": [\n    1,\n    2,\n  ], // list\n  \"b\": 3,\n}\n",
			func(t *testing.T, f *File) { add(2, "a")(t, f); set(3, "b")(t, f) },
		},
		{
			"tabs and Windows line endings",
			"{\r\n\t\"a\": 1 // one\r\n}\r\n",
			"{\r\n\t\"a\": 1, // one\r\n\t\"b\": {\r\n\t\t\"c\": [\r\n\t\t\t{\r\n\t\t\t\t\"d\": 1\r\n\t\t\t}\r\n\t\t]\r\n\t}\r\n}\r\n",
			add(map[string]int{"d": 1}, "b", "c"),
		},
		{
			"one line stays one line",
			`{"a":1,"b":[{"command":"x"}]}`,
			`{"a":1,"b":[{"command":"x"}, {"command":"y"}], "c":{"d":{"e":1}}}`,
			func(t *testing.T, f *File) { add(hook{"y"}, "b")(t, f); set(1, "c", "d", "e")(t, f) },
		},
		{
			"an empty file of one object",
			"{}",
			"{\n  \"a\": {\n    \"b\": 1\n  }\n}",
			set(1, "a", "b"),
		},
		{
			"an object with only a comment",
			"{\n  // nothing yet\n}\n",
			"{\n  // nothing yet\n  \"a\": 1\n}\n",
			set(1, "a"),
		},
		{
			"an object with only a line comment, inside one written on one line",
			"{\"hooks\": {// mine\n}}",
			"{\"hooks\": {// mine\n  \"x\": 1\n}}",
			set(1, "hooks", "x"),
		},
		{
			"a list created beside only a line comment",
			"{\"hooks\": { // mine\n  }}",
			"{\"hooks\": { // mine\n  \"stop\": [\n    1\n  ]\n  }}",
			add(1, "hooks", "stop"),
		},
		{
			"a list with only a line comment, inside an object on one line",
			"{\"l\": [ // mine\r\n]}",
			"{\"l\": [ // mine\r\n  1\r\n]}",
			add(1, "l"),
		},
		{
			"an object with only a block comment stays on one line",
			"{\"o\": {/* a\n b */}}",
			"{\"o\": {/* a\n b */\"x\": 1}}",
			set(1, "o", "x"),
		},
		{
			"a command keeps its characters",
			"{\n  \"hooks\": []\n}\n",
			"{\n  \"hooks\": [\n    {\n      \"command\": \"'/opt/flight deck' agent-hook cursor 2>/dev/null && echo '<{}>'\"\n    }\n  ]\n}\n",
			add(ours, "hooks"),
		},
		{
			"a key that needs escaping",
			"{\n  \"a\\/b\": 1\n}\n",
			"{\n  \"a\\/b\": 2,\n  \"q\\\"~/\": 3\n}\n",
			func(t *testing.T, f *File) { set(2, "a/b")(t, f); set(3, `q"~/`)(t, f) },
		},
		{
			"deleting keeps the comments on both sides",
			"{\n  \"a\": 1, // about a\n  // before ours\n  \"ours\": 2, // after ours\n  // about b\n  \"b\": 3\n}\n",
			"{\n  \"a\": 1, // about a\n  // before ours\n  // after ours\n  // about b\n  \"b\": 3\n}\n",
			del("ours"),
		},
		{
			"a comment on the deleted line does not move to the entry above",
			"{\n  \"a\": 1,\n  \"ours\": 2, // after ours\n  \"b\": 3\n}\n",
			"{\n  \"a\": 1,\n  // after ours\n  \"b\": 3\n}\n",
			del("ours"),
		},
		{
			"deleting keeps a comment before the entry's comma",
			"{\n  \"a\": 1,\n  \"ours\": 2 /* mine */, // after ours\n  \"b\": 3\n}\n",
			"{\n  \"a\": 1,\n  /* mine */ // after ours\n  \"b\": 3\n}\n",
			del("ours"),
		},
		{
			"deleting keeps a line comment before a comma on the next line",
			"{\n  \"ours\": 2 // mine\n  ,\n  \"b\": 3\n}\n",
			"{\n  // mine\n  \"b\": 3\n}\n",
			del("ours"),
		},
		{
			"deleting from a list on one line keeps a line comment before the comma",
			"{\"l\": [{\"command\": \"agent-hook\"} // mine\n    , 2]}",
			"{\"l\": [// mine\n     2]}",
			delOurs("l"),
		},
		{
			"deleting the last entry keeps a comment before its trailing comma",
			"{\n  \"a\": 1,\n  \"ours\": 2 /* mine */,\n}\n",
			"{\n  \"a\": 1,\n  /* mine */\n}\n",
			del("ours"),
		},
		{
			"deleting the only entry keeps a comment before its comma",
			"{\"o\": {\"ours\": 2 /* mine */,}}",
			"{\"o\": {/* mine */}}",
			del("o", "ours"),
		},
		{
			"comments inside the deleted entry go with it",
			"{\n  \"ours\" /* n */: /* v */ [1 /* e */],\n  \"b\": 3\n}\n",
			"{\n  \"b\": 3\n}\n",
			del("ours"),
		},
		{
			"deleting the last entry takes the comma before it",
			"{\n  \"a\": 1 /* x */, // about a\n  \"ours\": 2 // after ours\n}\n",
			"{\n  \"a\": 1 /* x */ // about a\n  // after ours\n}\n",
			del("ours"),
		},
		{
			"deleting the last entry keeps a trailing comma",
			"{\n  \"a\": 1,\n  \"ours\": 2,\n}\n",
			"{\n  \"a\": 1,\n}\n",
			del("ours"),
		},
		{
			"deleting the first entry",
			"{ // top\n  \"ours\": 1, \"b\": 2 }",
			"{ // top\n  \"b\": 2 }",
			del("ours"),
		},
		{
			"deleting the only entry",
			"{\n  \"a\": {\n    \"ours\": 1\n  }\n}\n",
			"{\n  \"a\": {}\n}\n",
			del("a", "ours"),
		},
		{
			"a list two tools share keeps the other's entries in order",
			`{
  "version": 1,
  "hooks": {
    "stop": [
      { "command": "first" }, // theirs
      { "command": "flightdeck agent-hook cursor" },
      { "command": "second", "timeout": 5 }
    ],
    "other": [{ "command": "third" }]
  }
}
`,
			`{
  "version": 1,
  "hooks": {
    "stop": [
      { "command": "first" }, // theirs
      { "command": "second", "timeout": 5 }
    ],
    "other": [{ "command": "third" }]
  }
}
`,
			delOurs("hooks", "stop"),
		},
	} {
		t.Run(tt.name, func(t *testing.T) {
			path := write(t, tt.before)
			f := open(t, path)
			tt.edit(t, f)
			if f.Changed() != (tt.before != tt.want) {
				t.Errorf("Changed() = %v", f.Changed())
			}
			must(t, f.Save(false))
			wantContent(t, path, tt.want)
			onlyFile(t, path)
		})
	}
}

// Connecting and removing again must leave the bytes that were there, in
// every shape of file: with the last entry followed by a comma, a comment,
// both or neither, on one line or on several.
func TestConnectThenRemoveRestoresTheBytes(t *testing.T) {
	for _, before := range []string{
		"{}",
		"{}\n",
		"{\n  // later\n}\n",
		`{"a":1}`,
		`{ "a": 1, "hooks": {"stop": [{"command": "x"}]} }`,
		`{ "a": 1 /* one */ }`,
		`{ "a": 1, /* one */ }`,
		"{\n  \"a\": 1\n}\n",
		"{\n  \"a\": 1,\n}\n",
		"{\n  \"a\": 1 // one\n}",
		"{\n  \"a\": 1, // one\n  // two\n\n}\n",
		"{\r\n\t\"a\": 1 /* x */ // one\r\n\t// two\r\n}\r\n",
		"{\n  \"hooks\": {\n    \"stop\": [\n      {\"command\": \"x\"} // theirs\n    ],\n  }\n}\n",
		"{\n  \"hooks\": {\n    \"stop\": [{\n      \"command\": \"x\"\n    }]\n  }\n}\n",
		"{\n  \"hooks\": {},\n  \"telemetry\": {}\n}\n",
		"{\n    \"telemetry\": {\n        \"enabled\": true\n    }, \"b\": 2}\n",
		"{\"hooks\": {// mine\n}}",
		"{\"hooks\": { // mine\n  }}",
		"{\"hooks\": {\"stop\": [ // mine\n]}, \"telemetry\": {/* a\n b */}}",
	} {
		t.Run(before, func(t *testing.T) {
			path := write(t, before)
			f := open(t, path)
			must(t, f.Set("http://localhost:4000/ingest", "telemetry", "otlpEndpoint"))
			must(t, f.Append(map[string]any{"command": "flightdeck agent-hook x", "timeout": 5}, "hooks", "stop"))
			must(t, f.Append(map[string]any{"command": "flightdeck agent-hook x"}, "hooks", "start"))
			must(t, f.Save(false))
			created := f.Created()

			// What the connector saves goes through JSON.
			saved, err := json.Marshal(created)
			must(t, err)
			created = nil
			must(t, json.Unmarshal(saved, &created))

			f = open(t, path)
			del("telemetry", "otlpEndpoint")(t, f)
			delOurs("hooks", "stop")(t, f)
			delOurs("hooks", "start")(t, f)
			must(t, f.Prune(created))
			must(t, f.Save(false))
			wantContent(t, path, before)
		})
	}
}

func TestPrune(t *testing.T) {
	const before = "{\n  \"mine\": {}\n}\n"
	path := write(t, before)
	f := open(t, path)
	must(t, f.Set(1, "hooks", "ours"))
	must(t, f.Append(1, "list"))
	must(t, f.Set(1, "mine", "ours"))
	want := [][]string{{"hooks"}, {"list"}}
	if got := f.Created(); !reflect.DeepEqual(got, want) {
		t.Fatalf("Created() = %q, want %q", got, want)
	}

	t.Run("an entry of ours is still there", func(t *testing.T) {
		text := string(f.doc.Pack())
		must(t, f.Prune(want))
		if got := string(f.doc.Pack()); got != text {
			t.Errorf("Prune changed it to\n%s", got)
		}
	})
	del("hooks", "ours")(t, f)
	del("mine", "ours")(t, f)
	must(t, f.Set("theirs", "list")) // no longer a list
	must(t, f.Prune(append(want, []string{"gone", "deeper"})))
	must(t, f.Save(false))
	wantContent(t, path, "{\n  \"mine\": {},\n  \"list\": \"theirs\"\n}\n")

	t.Run("a comment the user wrote inside", func(t *testing.T) {
		const text = "{\n  \"hooks\": {\n    // mine\n  }\n}\n"
		path := write(t, text)
		f := open(t, path)
		must(t, f.Prune([][]string{{"hooks"}}))
		if f.Changed() {
			t.Errorf("Prune took out an object with a comment: %s", f.doc.Pack())
		}
	})
}

func TestGet(t *testing.T) {
	f := open(t, write(t, "{\"a\": {\"b\": [1, 2, /* three */], }, \"n\": null}"))
	var list []int
	if found, err := f.Get(&list, "a", "b"); err != nil || !found || !reflect.DeepEqual(list, []int{1, 2}) {
		t.Errorf("Get(a.b) = %v, %v, %v", list, found, err)
	}
	var all map[string]any
	if found, err := f.Get(&all); err != nil || !found || len(all) != 2 {
		t.Errorf("Get() = %v, %v, %v", all, found, err)
	}
	for _, keys := range [][]string{{"x"}, {"x", "y"}, {"a", "x"}} {
		if found, err := f.Get(&list, keys...); err != nil || found {
			t.Errorf("Get(%q) = %v, %v; want not found", keys, found, err)
		}
	}
	if _, err := f.Get(&list, "a"); err == nil {
		t.Error("an object was read as a list")
	}
	if found, err := f.Delete("x", "y"); err != nil || found {
		t.Errorf("Delete of a missing key = %v, %v", found, err)
	}
	if n, err := f.DeleteFunc(isOurs, "x"); err != nil || n != 0 {
		t.Errorf("DeleteFunc on a missing list = %v, %v", n, err)
	}
	if f.Changed() {
		t.Error("reading changed the file")
	}
}

func TestOpenRefuses(t *testing.T) {
	const token = "ftd_0123456789abcdef0123456789abcdef"
	for _, tt := range []struct{ name, text, want string }{
		{"cut off", "{\n  \"a\": 1,", "line 2"},
		{"empty", "", "line 1"},
		{"no comma", "{\n  \"a\": 1\n  \"b\": 2\n}", "line 3, column 3"},
		{"a bad escape beside a token", "{\"h\": \"Bearer " + token + "\\x\"}", "line 1, column 7: invalid literal"},
		{"a bare word", "{\"h\": " + token + "}", "line 1"},
		{"a byte-order mark", "\ufeff{}", "line 1"},
		{"a list", "[1]", "does not hold a JSON object"},
		{"too large", "{\"a\": \"" + strings.Repeat("x", maxSize) + "\"}", "too large"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			path := write(t, tt.text)
			_, err := Open(path)
			if err == nil {
				t.Fatal("no error")
			}
			if !strings.Contains(err.Error(), path) || !strings.Contains(err.Error(), tt.want) {
				t.Errorf("error %q, want it to name the file and say %q", err, tt.want)
			}
			if strings.Contains(err.Error(), "ftd_") {
				t.Errorf("the error quotes a token: %q", err)
			}
			if content(t, path) != tt.text {
				t.Error("the file changed")
			}
		})
	}
	t.Run("a folder", func(t *testing.T) {
		if _, err := Open(t.TempDir()); err == nil || !strings.Contains(err.Error(), "not a regular file") {
			t.Errorf("error %v", err)
		}
	})
}

// The parser has no nesting limit, and Go ends the process when a stack
// outgrows its bound: the deepest file that is read must not get there.
func TestDeepestNesting(t *testing.T) {
	const half = maxBrackets - 1
	path := write(t, `{"a": `+strings.Repeat("[", half)+strings.Repeat("]", half)+"}")
	f := open(t, path)
	must(t, f.Set(1, "b"))
	must(t, f.Save(false))

	for _, text := range []string{
		strings.Repeat("[", maxSize),
		`{"a": ` + strings.Repeat(`{"a":`, maxBrackets),
	} {
		path := write(t, text)
		if _, err := Open(path); err == nil || !strings.Contains(err.Error(), path+" has too many objects and lists") {
			t.Errorf("error %v", err)
		}
	}
}

func TestEditRefuses(t *testing.T) {
	const text = "{\n  \"s\": \"text\", \"n\": null, \"l\": [1], \"o\": {},\n  \"d\": {\"x\": 1}, \"d\": {\"x\": 2}\n}\n"
	path := write(t, text)
	f := open(t, path)
	remove := func(keys ...string) error { _, err := f.Delete(keys...); return err }
	removeFrom := func(keys ...string) error { _, err := f.DeleteFunc(isOurs, keys...); return err }
	for _, tt := range []struct {
		name string
		err  error
		want string
	}{
		{"set under a string", f.Set(1, "s", "x"), `"s" is not a JSON object`},
		{"set under null", f.Set(1, "n", "x", "y"), `"n" is not a JSON object`},
		{"set under a list", f.Set(1, "l", "0"), `"l" is not a JSON object`},
		{"append to an object", f.Append(1, "o"), `"o" is not a list`},
		{"append under a string", f.Append(1, "s", "x"), `"s" is not a JSON object`},
		{"set under a key given twice", f.Set(1, "d", "y"), `"d" twice`},
		{"set a key given twice", f.Set(1, "d"), `"d" twice`},
		{"delete a key given twice", remove("d"), `"d" twice`},
		{"delete under a list", remove("l", "0"), `"l" is not a JSON object`},
		{"delete from an object", removeFrom("o"), `"o" is not a list`},
		{"a value JSON cannot hold", f.Set(func() {}, "o", "x"), "unsupported type"},
		{"set nothing", f.Set(1), "no key"},
		{"append to nothing", f.Append(1), "no list"},
		{"delete nothing", remove(), "no key"},
	} {
		if tt.err == nil || !strings.Contains(tt.err.Error(), tt.want) || !strings.Contains(tt.err.Error(), path) {
			t.Errorf("%s: error %v, want it to name the file and say %q", tt.name, tt.err, tt.want)
		}
	}
	if f.Changed() || len(f.Created()) != 0 {
		t.Errorf("a refused edit changed the document: %s", f.doc.Pack())
	}
}

func TestNewFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "settings.json")
	f := open(t, path)
	if f.Exists() {
		t.Error("Exists() for a file that is not there")
	}
	must(t, f.Set(1, "version"))
	must(t, f.Save(false))
	wantContent(t, path, "{\n  \"version\": 1\n}\n")
	wantMode(t, path, 0o600)
	if !f.Exists() || f.Changed() {
		t.Errorf("after Save: Exists() = %v, Changed() = %v", f.Exists(), f.Changed())
	}

	// The same File goes on: a plan has several steps.
	must(t, f.Set(2, "version"))
	must(t, f.Save(false))
	wantContent(t, path, "{\n  \"version\": 2\n}\n")

	must(t, f.Remove())
	if _, err := os.Stat(path); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("after Remove: %v", err)
	}
	must(t, f.Remove())

	t.Run("its folder is not created", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "missing", "settings.json")
		f := open(t, path)
		if err := f.Save(false); !errors.Is(err, fs.ErrNotExist) || !strings.Contains(err.Error(), path) {
			t.Errorf("error %v", err)
		}
		if _, err := os.Stat(filepath.Dir(path)); !errors.Is(err, fs.ErrNotExist) {
			t.Errorf("the folder: %v", err)
		}
	})
}

func wantMode(t *testing.T, path string, want fs.FileMode) {
	t.Helper()
	if runtime.GOOS == "windows" {
		return
	}
	info, err := os.Stat(path)
	must(t, err)
	if got := info.Mode().Perm(); got != want {
		t.Errorf("mode %o, want %o", got, want)
	}
}

func TestPermissions(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows has no permission bits")
	}
	path := write(t, "{}\n")
	for _, tt := range []struct {
		name       string
		mode, want fs.FileMode
		private    bool
	}{
		{"kept", 0o640, 0o640, false},
		{"wider than the umask, kept", 0o666, 0o666, false},
		{"private", 0o644, 0o600, true},
		{"private, and already narrower", 0o400, 0o400, true},
	} {
		must(t, os.Chmod(path, tt.mode))
		f := open(t, path)
		must(t, f.Set(tt.name, "key"))
		must(t, f.Save(tt.private))
		t.Log(tt.name)
		wantMode(t, path, tt.want)
	}

	t.Run("private with nothing else to change", func(t *testing.T) {
		must(t, os.Chmod(path, 0o644))
		before := content(t, path)
		must(t, open(t, path).Save(true))
		wantMode(t, path, 0o600)
		wantContent(t, path, before)
	})
}

func TestSaveWithoutAnEditWritesNothing(t *testing.T) {
	path := write(t, "{ \"a\" : 1 }")
	before, err := os.Stat(path)
	must(t, err)
	f := open(t, path)
	must(t, f.Set(1, "a"))
	must(t, f.Save(false))
	after, err := os.Stat(path)
	must(t, err)
	if !os.SameFile(before, after) {
		t.Error("the file was replaced")
	}
}

func symlink(t *testing.T, to, link string) {
	t.Helper()
	if err := os.Symlink(to, link); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("this account may not create symbolic links: %v", err)
		}
		t.Fatal(err)
	}
}

func TestSymbolicLink(t *testing.T) {
	// A dotfiles repository, linked into the home as people do: the
	// folder through one link, the file through two more.
	root, err := filepath.EvalSymlinks(t.TempDir())
	must(t, err)
	must(t, os.MkdirAll(filepath.Join(root, "dotfiles", "gemini"), 0o755))
	target := filepath.Join(root, "dotfiles", "real.json")
	symlink(t, filepath.Join(root, "dotfiles", "gemini"), filepath.Join(root, ".gemini"))
	symlink(t, "middle.json", filepath.Join(root, "dotfiles", "gemini", "settings.json"))
	symlink(t, filepath.Join("..", "real.json"), filepath.Join(root, "dotfiles", "gemini", "middle.json"))
	path := filepath.Join(root, ".gemini", "settings.json")

	for _, step := range []string{"a link to a file that is not there yet", "a link to a file"} {
		f := open(t, path)
		if f.Target() != target {
			t.Fatalf("%s: Target() = %s, want %s", step, f.Target(), target)
		}
		must(t, f.Set(step, "key"))
		must(t, f.Save(false))
		wantContent(t, target, "{\n  \"key\": \""+step+"\"\n}\n")
		if info, err := os.Lstat(path); err != nil || info.Mode()&fs.ModeSymlink == 0 {
			t.Fatalf("%s: the link is gone: %v, %v", step, info, err)
		}
	}

	t.Run("pointed elsewhere meanwhile", func(t *testing.T) {
		f := open(t, path)
		must(t, f.Set(1, "key"))
		other := filepath.Join(root, "other.json")
		before := content(t, target)
		must(t, os.WriteFile(other, []byte(before), 0o644))
		link := filepath.Join(root, "dotfiles", "gemini", "middle.json")
		must(t, os.Remove(link))
		symlink(t, other, link)
		if err := f.Save(false); !errors.Is(err, ErrChanged) {
			t.Errorf("Save = %v, want ErrChanged", err)
		}
		wantContent(t, target, before)
		wantContent(t, other, before)
	})

	t.Run("a circle", func(t *testing.T) {
		loop := filepath.Join(root, "loop.json")
		symlink(t, "loop.json", loop)
		if _, err := Open(loop); err == nil || !strings.Contains(err.Error(), loop) {
			t.Errorf("error %v", err)
		}
	})
}

func TestChangedMeanwhile(t *testing.T) {
	for _, tt := range []struct {
		name   string
		before string // "" for no file
		change func(path string) error
		want   string // "" for no file
	}{
		{"written", "{}", func(p string) error { return os.WriteFile(p, []byte(`{"theirs":1}`), 0o644) }, `{"theirs":1}`},
		{"deleted", "{}", os.Remove, ""},
		{"created", "", func(p string) error { return os.WriteFile(p, []byte(`{"theirs":1}`), 0o644) }, `{"theirs":1}`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "settings.json")
			if tt.before != "" {
				must(t, os.WriteFile(path, []byte(tt.before), 0o644))
			}
			f := open(t, path)
			must(t, f.Set(1, "ours"))
			must(t, tt.change(path))
			err := f.Save(true)
			if !errors.Is(err, ErrChanged) || !strings.Contains(err.Error(), path) || !strings.Contains(err.Error(), "run the command again") {
				t.Errorf("Save = %v", err)
			}
			if tt.before != "" {
				if err := f.Remove(); !errors.Is(err, ErrChanged) {
					t.Errorf("Remove = %v", err)
				}
			}
			if tt.want == "" {
				if _, err := os.Stat(path); !errors.Is(err, fs.ErrNotExist) {
					t.Errorf("the file came back: %v", err)
				}
				return
			}
			wantContent(t, path, tt.want)
			onlyFile(t, path)
		})
	}
}

func TestCrashBeforeTheRenameLeavesTheOldFile(t *testing.T) {
	const before = "{\n  \"a\": 1 // one\n}\n"
	path := write(t, before)
	cmd := exec.Command(os.Args[0])
	cmd.Env = append(os.Environ(), crashEnv+"="+path)
	out, err := cmd.CombinedOutput()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.ExitCode() != crashStatus {
		t.Fatalf("the child ended with %v: %s", err, out)
	}
	wantContent(t, path, before)
	wantMode(t, path, 0o644)

	// What the crash left behind is private and does not stop the next run.
	left, err := filepath.Glob(filepath.Join(filepath.Dir(path), ".settings.json.*.tmp"))
	must(t, err)
	if len(left) != 1 {
		t.Fatalf("the crash left %q, want one temporary file", left)
	}
	wantMode(t, left[0], 0o600)
	f := open(t, path)
	must(t, f.Set("new", "key"))
	must(t, f.Save(false))
	wantContent(t, path, "{\n  \"a\": 1, // one\n  \"key\": \"new\"\n}\n")
}

func TestFailedRenameLeavesTheOldFile(t *testing.T) {
	refused := errors.New("refused")
	rename = func(string, string) error { return refused }
	defer func() { rename = os.Rename }()
	path := write(t, "{}")
	f := open(t, path)
	must(t, f.Set(1, "a"))
	if err := f.Save(false); !errors.Is(err, refused) || !strings.Contains(err.Error(), path) {
		t.Errorf("Save = %v", err)
	}
	wantContent(t, path, "{}")
	onlyFile(t, path)
	if !f.Changed() {
		t.Error("the edit is reported as written")
	}
}

// A fault in the edit itself must refuse the write.
func TestVerifyRefusesADamagedDocument(t *testing.T) {
	const before = "{\n  \"a\": 1,\n  \"b\": 2\n}\n"
	for _, extra := range []string{" // swallows the next key", " \"x\": 1, ", " }"} {
		path := write(t, before)
		f := open(t, path)
		*composite{f.doc.Value}.before(1) = []byte(extra)
		if err := f.Save(false); err == nil || !strings.Contains(err.Error(), path) {
			t.Errorf("%q: Save = %v", extra, err)
		}
		wantContent(t, path, before)
	}
}

// FuzzEdits: whatever parses, adding and removing keys leaves everything
// else as it was, and Save's own check never has to refuse.
func FuzzEdits(f *testing.F) {
	f.Add("{\"a\": 1, // x\n \"l\": [1, /* y */ 2,], }", "a", "l")
	f.Add("{\r\n\t\"a\": {} /* z */\r\n}", "a", "b")
	f.Add("{/**/}", "", "a")
	f.Add("{\"l\": [ // x\n]}", "a", "l")
	f.Add("{\"o\": {// x\n}, \"l\": [// y\n  ]}", "o", "l")
	f.Fuzz(func(t *testing.T, text, key, list string) {
		file, err := Open(write(t, text))
		if err != nil || key == list || !utf8.ValidString(key) || !utf8.ValidString(list) {
			return
		}
		var before, after map[string]json.RawMessage
		if _, err := file.Get(&before); err != nil {
			return
		}
		comments := countComments(t, text)
		if file.Set("new", key) != nil || file.Append("agent-hook", list) != nil {
			return
		}
		must(t, file.Save(false))
		if _, err := file.DeleteFunc(isOurs, list); err != nil {
			t.Fatal(err)
		}
		must(t, file.Prune(file.Created()))
		must(t, file.Save(false))
		if _, had := before[key]; !had {
			del(key)(t, file)
			must(t, file.Save(false))
			if got := countComments(t, string(file.data)); got != comments {
				t.Errorf("%d comments became %d:\n%s\n---\n%s", comments, got, text, file.data)
			}
		}
		_, err = open(t, file.path).Get(&after)
		must(t, err)
		for _, m := range []map[string]json.RawMessage{before, after} {
			delete(m, key)
		}
		if len(before) != len(after) {
			t.Fatalf("keys %v became %v", before, after)
		}
		for k, v := range before {
			if k != list && string(v) != string(after[k]) {
				t.Errorf("%q changed from %s to %s", k, v, after[k])
			}
		}
	})
}

// countComments counts the comments of a file by walking its extras.
func countComments(t *testing.T, text string) int {
	t.Helper()
	doc, err := hujson.Parse([]byte(text))
	must(t, err)
	n := 0
	count := func(extra []byte) {
		for end := commentsEnd(extra); end > 0; end = commentsEnd(extra) {
			n++
			extra = extra[len(leadingSpace(extra)):]
			if extra[1] == '*' {
				extra = extra[2+strings.Index(string(extra[2:]), "*/")+2:]
			} else if i := strings.IndexByte(string(extra), '\n'); i >= 0 {
				extra = extra[i:]
			} else {
				extra = nil
			}
		}
	}
	for v := range doc.All() {
		count(v.BeforeExtra)
		count(v.AfterExtra)
		if v.Value.Kind() == '{' || v.Value.Kind() == '[' {
			count(*composite{v.Value}.after())
		}
	}
	return n
}
