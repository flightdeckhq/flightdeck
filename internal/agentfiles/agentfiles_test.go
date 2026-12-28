package agentfiles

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

	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

const testToken = "ftd_0123456789abcdef0123456789abcdef"

// crashEnv makes the test binary save over the file it names and die where
// Save would rename.
const crashEnv = "AGENTFILES_TEST_CRASH"

const crashStatus = 7

// srvCodexHash begins the SHA-256 of "/srv/codex".
const srvCodexHash = "0d03e7c91cff"

func TestMain(m *testing.M) {
	if path := os.Getenv(crashEnv); path != "" {
		rename = func(string, string) error {
			os.Exit(crashStatus)
			return nil
		}
		p, err := Of(path)
		if err == nil {
			err = p.Save(File{Server: "http://localhost:4200", Token: testToken})
		}
		panic(err)
	}
	os.Exit(m.Run())
}

// testHome makes a folder of the test's own the one the default data dir
// is in, and returns the agents folder there.
func testHome(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("LOCALAPPDATA", home)
	return filepath.Join(datadir.Default(), datadir.AgentsDir)
}

func place(t *testing.T, id, home, usual string) Place {
	t.Helper()
	p, err := At(id, home, usual)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func save(t *testing.T, p Place, f File) {
	t.Helper()
	if err := p.Save(f); err != nil {
		t.Fatal(err)
	}
}

func names(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var out []string
	for _, e := range entries {
		out = append(out, e.Name())
	}
	return out
}

func wantMode(t *testing.T, path string, want fs.FileMode) {
	t.Helper()
	if runtime.GOOS == "windows" {
		return // it keeps no such bits
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.Mode().Perm(); got != want {
		t.Errorf("%s has mode %04o, want %04o", path, got, want)
	}
}

func TestSaveAndLoad(t *testing.T) {
	dir := testHome(t)
	p := place(t, "codex", "", "")
	if p.File != filepath.Join(dir, "codex.json") || p.State != filepath.Join(dir, "codex") {
		t.Fatalf("place = %+v", p)
	}
	if _, err := p.Load(); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("Load with nothing saved = %v", err)
	}
	want := File{
		Server: "https://fd.example.com", API: "https://api.example.com", Token: testToken,
		User: "ana", Hostname: "ana-laptop", Flavor: "codex",
		CapturePrompts: true, CaptureToolInputs: true, Enforcement: true,
		BillingMode: "metered", WrittenBy: "v0.12.0", Agent: json.RawMessage(`{"replaced":{}}`),
	}
	save(t, p, want)
	wantMode(t, p.File, 0o600)
	wantMode(t, dir, 0o700)
	got, err := p.Load()
	if err != nil {
		t.Fatal(err)
	}
	want.Version = Version
	got.Agent = json.RawMessage(strings.Join(strings.Fields(string(got.Agent)), ""))
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("Load = %+v, want %+v", got, want)
	}

	// Other programs read the file: its keys are a contract.
	data, err := os.ReadFile(p.File)
	if err != nil {
		t.Fatal(err)
	}
	var keys map[string]any
	if err := json.Unmarshal(data, &keys); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"version", "server", "api", "token", "user", "hostname", "flavor", "capture_prompts",
		"capture_tool_inputs", "enforcement", "billing_mode", "written_by", "agent"} {
		if _, ok := keys[key]; !ok {
			t.Errorf("the file has no %q", key)
		}
	}
}

// A file or a folder that was there with a wider mode is private after a
// save: the file holds a token.
func TestSaveMakesPrivate(t *testing.T) {
	dir := testHome(t)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	p := place(t, "codex", "", "")
	if err := os.WriteFile(p.File, []byte(`{"version":1}`), 0o644); err != nil {
		t.Fatal(err)
	}
	save(t, p, File{Token: testToken})
	wantMode(t, p.File, 0o600)
	wantMode(t, dir, 0o700)
}

func TestACrashBeforeTheRenameLeavesTheOldFile(t *testing.T) {
	dir := testHome(t)
	p := place(t, "codex", "", "")
	other := place(t, "cursor", "", "")
	save(t, p, File{Server: "http://localhost:4100"})
	before, err := os.ReadFile(p.File)
	if err != nil {
		t.Fatal(err)
	}
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(self)
	cmd.Env = append(os.Environ(), crashEnv+"="+p.File)
	var exit *exec.ExitError
	if out, err := cmd.CombinedOutput(); !errors.As(err, &exit) || exit.ExitCode() != crashStatus {
		t.Fatalf("the crash: %v\n%s", err, out)
	}
	if after, _ := os.ReadFile(p.File); string(after) != string(before) {
		t.Fatalf("after the crash the file holds:\n%s", after)
	}
	// What the crash left holds the token; nobody else may read it, and it
	// goes with the next save of this agent and not with another's.
	left := names(t, dir)
	if len(left) != 2 {
		t.Fatalf("the folder holds %q, want the file and one temporary file", left)
	}
	for _, name := range left {
		wantMode(t, filepath.Join(dir, name), 0o600)
	}
	save(t, other, File{})
	if got := names(t, dir); len(got) != 3 {
		t.Fatalf("another agent's save left %q", got)
	}
	save(t, p, File{Server: "http://localhost:4200"})
	if got := names(t, dir); !reflect.DeepEqual(got, []string{"codex.json", "cursor.json"}) {
		t.Fatalf("the folder holds %q", got)
	}
}

func TestAFailedRenameLeavesTheOldFile(t *testing.T) {
	dir := testHome(t)
	p := place(t, "codex", "", "")
	save(t, p, File{Server: "http://localhost:4100"})
	refused := errors.New("refused")
	rename = func(string, string) error { return refused }
	defer func() { rename = os.Rename }()
	err := p.Save(File{Server: "http://localhost:4200", Token: testToken})
	if !errors.Is(err, refused) || !strings.Contains(err.Error(), p.File) || strings.Contains(err.Error(), testToken) {
		t.Fatalf("Save = %v", err)
	}
	if f, err := p.Load(); err != nil || f.Server != "http://localhost:4100" {
		t.Fatalf("Load = %+v, %v", f, err)
	}
	if got := names(t, dir); len(got) != 1 {
		t.Fatalf("the folder holds %q", got)
	}
}

func TestAFileOfANewerFlightdeckIsLeftAlone(t *testing.T) {
	dir := testHome(t)
	p := place(t, "codex", "", "")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	// Another type for a member this version knows, as a later format may.
	newer := `{"version":2,"written_by":"v9.0.0","server":{"url":"x"},"token":"` + testToken + `"}`
	if err := os.WriteFile(p.File, []byte(newer), 0o600); err != nil {
		t.Fatal(err)
	}
	_, loadErr := p.Load()
	for _, err := range []error{loadErr, p.Save(File{})} {
		if !errors.Is(err, ErrNewer) || !strings.Contains(err.Error(), "v9.0.0") || strings.Contains(err.Error(), testToken) {
			t.Errorf("err = %v; want ErrNewer naming the version", err)
		}
	}
	if data, _ := os.ReadFile(p.File); string(data) != newer {
		t.Fatalf("the file holds %s", data)
	}
}

func TestLoadRefusesWhatConnectDidNotWrite(t *testing.T) {
	for _, text := range []string{"", "[]", "{", `{"server":"x"}`, `{"version":0}`, `{"version":-1}`, `{"version":"` + testToken + `"}`,
		`{"version":1,"capture_prompts":"` + testToken + `"}`, testToken, strings.Repeat(" ", maxBytes) + `{"version":1}`} {
		dir := testHome(t)
		p := place(t, "codex", "", "")
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p.File, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
		f, err := p.Load()
		if err == nil || !strings.Contains(err.Error(), p.File) || strings.Contains(err.Error(), "ftd_") || !reflect.DeepEqual(f, File{}) {
			t.Errorf("Load of %.40q = %+v, %v", text, f, err)
		}
		// It is of no use to anybody, so connecting again writes over it.
		save(t, p, File{})
	}
	testHome(t)
	p := place(t, "codex", "", "")
	if err := os.MkdirAll(p.File, 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := p.Load(); err == nil {
		t.Error("a folder was read as a file")
	}
}

func TestASecondHomeHasItsOwnFiles(t *testing.T) {
	dir := testHome(t)
	usual := filepath.Join(filepath.Dir(dir), ".codex")
	first := place(t, "codex", "", usual)
	for _, same := range []string{usual, usual + string(filepath.Separator)} {
		if got := place(t, "codex", same, usual); got != first {
			t.Errorf("the usual home spelled out has %+v, want %+v", got, first)
		}
	}
	moved := filepath.Join(filepath.Dir(dir), "work", ".codex")
	second := place(t, "codex", moved, usual)
	name := strings.TrimPrefix(filepath.Base(second.State), "codex-")
	if len(name) != homeDigits || strings.Trim(name, "0123456789abcdef") != "" || second.File != second.State+".json" {
		t.Fatalf("a moved home has %+v", second)
	}
	if third := place(t, "codex", moved+"2", usual); third == second {
		t.Error("two moved homes share files")
	}
	save(t, first, File{Server: "http://localhost:4100"})
	save(t, second, File{Server: "http://localhost:4200"})
	if err := second.Remove(); err != nil {
		t.Fatal(err)
	}
	if f, err := first.Load(); err != nil || f.Server != "http://localhost:4100" {
		t.Fatalf("removing one home touched the other: %+v, %v", f, err)
	}
	if runtime.GOOS != "windows" {
		// Pinned: an installed hook names the file, and a later version must
		// find the same one. printf %s /srv/codex | sha256sum
		if got := place(t, "codex", "/srv/codex", usual); filepath.Base(got.File) != "codex-"+srvCodexHash+".json" {
			t.Errorf("/srv/codex is saved in %s", got.File)
		}
	}
}

func TestTheDataDirVariableDoesNotMoveTheFile(t *testing.T) {
	dir := testHome(t)
	t.Setenv("FLIGHTDECK_DATA_DIR", t.TempDir())
	if p := place(t, "codex", "", ""); filepath.Dir(p.File) != dir {
		t.Fatalf("saved in %s, want %s", p.File, dir)
	}
}

func TestRemove(t *testing.T) {
	dir := testHome(t)
	p, other := place(t, "codex", "", ""), place(t, "cursor", "", "")
	if err := p.Remove(); err != nil {
		t.Fatalf("Remove with nothing saved: %v", err)
	}
	save(t, p, File{})
	save(t, other, File{})
	if err := os.MkdirAll(p.State, 0o700); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{filepath.Join(p.State, "a.json"), filepath.Join(dir, ".codex.json.123.tmp")} {
		if err := os.WriteFile(path, nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := p.Remove(); err != nil {
		t.Fatal(err)
	}
	if got := names(t, dir); !reflect.DeepEqual(got, []string{"cursor.json"}) {
		t.Fatalf("the folder holds %q", got)
	}
	if err := other.Remove(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(dir); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("the empty folder is still there: %v", err)
	}
	if _, err := os.Stat(filepath.Dir(dir)); err != nil {
		t.Errorf("the data dir went too: %v", err)
	}
}

// Remove deletes the folder named after the file, so a path that is not
// one connect makes is refused before anything else.
func TestOfRefusesAnotherFile(t *testing.T) {
	root := t.TempDir()
	agents := filepath.Join(root, "agents")
	if p, err := Of(filepath.Join(agents, "codex.json")); err != nil || p.State != filepath.Join(agents, "codex") {
		t.Fatalf("Of = %+v, %v", p, err)
	}
	for _, path := range []string{
		"", "agents/codex.json", filepath.Join(root, "codex.json"), filepath.Join(agents, "codex"), filepath.Join(agents, ".json"),
		filepath.Join(agents, "...json"), agents + "/x/../codex.json", agents,
	} {
		if p, err := Of(path); err == nil {
			t.Errorf("Of(%q) = %+v", path, p)
		}
	}
}

func TestForRun(t *testing.T) {
	on := File{Server: "http://localhost:4100", API: "http://localhost:4101", Token: testToken, User: "ana", Hostname: "laptop", Flavor: "codex",
		CapturePrompts: true, CaptureToolInputs: true, Enforcement: true, BillingMode: "metered"}
	off := on
	off.CapturePrompts, off.CaptureToolInputs, off.Enforcement = false, false, false
	with := func(change func(*File)) File {
		f := on
		change(&f)
		return f
	}
	elsewhere := map[string]string{
		"FLIGHTDECK_SERVER": "https://company.example.com", "FLIGHTDECK_TOKEN": "tok_dev", "FLIGHTDECK_API_URL": "https://api.example.com",
		"FLIGHTDECK_HOSTNAME": "other", "FLIGHTDECK_AGENT_NAME": "other", "FLIGHTDECK_BILLING_MODE": "local",
	}
	for _, tc := range []struct {
		name         string
		saved        File
		env          map[string]string
		ownTelemetry bool
		want         File
	}{
		{"nothing set", on, nil, false, on},
		{"another server and identity", on, elsewhere, false, on},
		{"nothing can be turned on", off, map[string]string{CapturePromptsVar: "true", CaptureToolInputsVar: "1", EnforcementVar: "1"}, false, off},
		{"prompts off takes tool inputs too", on, map[string]string{CapturePromptsVar: "false", CaptureToolInputsVar: "true"}, false,
			with(func(f *File) { f.CapturePrompts, f.CaptureToolInputs = false, false })},
		{"tool inputs off", on, map[string]string{CaptureToolInputsVar: " Off "}, false, with(func(f *File) { f.CaptureToolInputs = false })},
		{"stops off", on, map[string]string{EnforcementVar: "0"}, false, with(func(f *File) { f.Enforcement = false })},
		{"content in the agent's own telemetry", on, map[string]string{CapturePromptsVar: "false", CaptureToolInputsVar: "false", EnforcementVar: "no"}, true,
			with(func(f *File) { f.Enforcement = false })},
		{"an unknown word", on, map[string]string{CapturePromptsVar: "nope", EnforcementVar: ""}, false, on},
	} {
		if got := tc.saved.ForRun(func(name string) string { return tc.env[name] }, tc.ownTelemetry); !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s: %+v, want %+v", tc.name, got, tc.want)
		}
	}
}
