package fakeagent

import (
	"bufio"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"github.com/pelletier/go-toml/v2"
)

// CodexVersion is the Codex the stand-in answers as.
const CodexVersion = "0.180.0"

// The lines Codex prints when it does not have a subcommand, and for
// app-server. A Codex without app-server takes the word for a prompt and
// prints the first with exit status 0.
const (
	codexHelp = `Codex CLI

If no subcommand is specified, options will be forwarded to the interactive CLI.

Usage: codex [OPTIONS] [PROMPT]
       codex [OPTIONS] <COMMAND> [ARGS]
`
	codexAppServerHelp = `[experimental] Run the app server or related tooling

Usage: codex app-server [OPTIONS] [COMMAND]
`
)

// codex stands in for the Codex CLI. Its answers are those of Codex 0.180.0
// as recorded, over the config.toml of CODEX_HOME (~/.codex without). It
// differs in what no caller may rely on: config/read holds only what the
// file has, a write loses comments, a value is checked for nothing, and
// currentHash is a hash of its own.
//
// Its steps are version, help (app-server --help), mcp and app-server. Its
// own modes, all of app-server:
//
//	silent     reads what it is asked and never answers
//	dies       ends after initialize, with a value of the file on stderr
//	orphans    dies and leaves a child that holds the output
//	unordered  the first answer after initialize waits for the second
//	lingers    stays when its stdin is closed
//	conflict   every write meets a file that changed
//	refused    every write is refused with a message that quotes the value
//	managed    a write is made and has no effect: a policy sets the key
func codex(s *stand) int {
	words := strings.Join(s.args, " ")
	step := map[string]string{"--version": "version", "app-server --help": "help", "app-server": "app-server"}[words]
	if len(s.args) >= 3 && s.args[0] == "mcp" && s.args[len(s.args)-1] == "--json" {
		step = "mcp"
	}
	if step == "" {
		s.fail("fake codex: unexpected command: %s", words)
		return 64
	}
	if status, done := s.fault(step); done {
		return status
	}
	switch step {
	case "version":
		s.print("codex-cli %s\n", CodexVersion)
	case "help":
		if s.has("old", step) {
			s.print("%s", codexHelp)
		} else {
			s.print("%s", codexAppServerHelp)
		}
	case "mcp":
		return s.codexMCP()
	case "app-server":
		return s.codexAppServer()
	}
	return 0
}

func codexHome() string {
	if home := os.Getenv("CODEX_HOME"); home != "" {
		return home
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".codex")
}

type table = map[string]any

func readCodexConfig() (table, error) {
	config := table{}
	data, err := os.ReadFile(filepath.Join(codexHome(), "config.toml"))
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	return config, toml.Unmarshal(data, &config)
}

func sub(t table, key string) table {
	v, _ := t[key].(table)
	return v
}

// codexMCP answers `codex mcp list --json` and `codex mcp get <name> --json`.
func (s *stand) codexMCP() int {
	config, err := readCodexConfig()
	if err != nil {
		s.fail("Error: %v", err)
		return 1
	}
	servers := sub(config, "mcp_servers")
	describe := func(name string) table {
		server := sub(servers, name)
		transport := table{"type": "stdio", "command": server["command"], "args": server["args"], "env": server["env"], "env_vars": []any{}, "cwd": server["cwd"]}
		if server["args"] == nil {
			transport["args"] = []any{}
		}
		if url, ok := server["url"]; ok {
			transport = table{"type": "streamable_http", "url": url, "bearer_token_env_var": server["bearer_token_env_var"], "http_headers": server["http_headers"]}
		}
		return table{"name": name, "enabled": server["enabled"] != false, "disabled_reason": nil, "transport": transport}
	}
	var answer any
	switch {
	case s.args[1] == "get" && len(s.args) == 4:
		if servers[s.args[2]] == nil {
			s.fail("Error: No MCP server named '%s' found.", s.args[2])
			return 1
		}
		answer = describe(s.args[2])
	case s.args[1] == "list" && len(s.args) == 3:
		list := []table{}
		for _, name := range slices.Sorted(maps.Keys(servers)) {
			list = append(list, describe(name))
		}
		answer = list
	default:
		s.fail("fake codex: unexpected command: %s", strings.Join(s.args, " "))
		return 64
	}
	data, err := json.MarshalIndent(answer, "", "  ")
	if err != nil {
		s.fail("fake codex: %v", err)
		return 1
	}
	s.print("%s\n", data)
	return 0
}

type rpcRequest struct {
	ID     json.RawMessage `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params"`
}

// rpcError is an answer that refuses.
type rpcError struct {
	Code    int    `json:"code"`
	Data    table  `json:"data,omitempty"`
	Message string `json:"message"`
}

func invalid(format string, a ...any) *rpcError {
	return &rpcError{Code: -32600, Message: fmt.Sprintf(format, a...)}
}

func (s *stand) codexAppServer() int {
	const step = "app-server"
	send := func(v any) {
		data, err := json.Marshal(v)
		if err != nil {
			s.fail("fake codex: %v", err)
			return
		}
		s.print("%s\n", data)
	}
	var (
		initialized bool
		held        any
		holding     = s.has("unordered", step)
	)
	lines := bufio.NewReader(s.in)
	for {
		line, err := lines.ReadBytes('\n')
		if err != nil {
			break
		}
		var q rpcRequest
		if json.Unmarshal(line, &q) != nil || q.ID == nil || s.has("silent", step) {
			continue // Codex logs a line it cannot read and goes on
		}
		var result any
		var refused *rpcError
		switch {
		case q.Method == "initialize" && initialized:
			refused = invalid("Already initialized")
		case q.Method != "initialize" && !initialized:
			refused = invalid("Not initialized")
		default:
			result, refused = s.codexAnswer(q)
		}
		answer := table{"id": q.ID, "result": result}
		if refused != nil {
			answer = table{"id": q.ID, "error": refused}
		}
		switch {
		case !initialized:
			send(answer)
			initialized = q.Method == "initialize"
			// Codex says things nobody asked for.
			send(table{"method": "configWarning", "params": table{"summary": "a warning", "details": nil}, "emittedAtMs": 1})
			if s.has("orphans", step) {
				s.child()
				return 101
			}
			if s.has("dies", step) {
				data, _ := os.ReadFile(filepath.Join(codexHome(), "config.toml"))
				s.fail("panicked at:\n%s", data)
				return 101
			}
		case holding:
			held, holding = answer, false
		default:
			send(answer)
			if held != nil {
				send(held)
				held = nil
			}
		}
	}
	if held != nil {
		send(held)
	}
	if s.has("lingers", step) {
		s.hang()
	}
	return 0
}

func (s *stand) codexAnswer(q rpcRequest) (any, *rpcError) {
	path := filepath.Join(codexHome(), "config.toml")
	methods := []string{"initialize", "configRequirements/read", "config/read", "hooks/list", "config/batchWrite"}
	if s.has("old", "app-server") {
		methods = methods[:1]
	}
	if !slices.Contains(methods, q.Method) {
		return nil, invalid("Invalid request: unknown variant `%s`, expected one of `%s`", q.Method, strings.Join(methods, "`, `"))
	}
	switch q.Method {
	case "initialize":
		return table{"userAgent": "flightdeck/" + CodexVersion, "codexHome": codexHome(), "platformFamily": "unix", "platformOs": "linux"}, nil
	case "configRequirements/read":
		return table{"requirements": nil}, nil
	}
	config, err := readCodexConfig()
	if err != nil {
		return nil, &rpcError{Code: -32603, Message: "failed to read configuration layers: " + path + ": " + err.Error()}
	}
	switch q.Method {
	case "config/read":
		var p struct {
			IncludeLayers bool `json:"includeLayers"`
		}
		if err := json.Unmarshal(q.Params, &p); err != nil {
			return nil, invalid("Invalid request: %v", err)
		}
		version := codexHash(config)
		redactHeaders(config)
		answer := table{"config": config, "origins": table{}, "layers": nil}
		if p.IncludeLayers {
			answer["layers"] = []table{{"name": table{"type": "user", "file": path, "profile": nil}, "version": version, "config": config}}
		}
		return answer, nil
	case "hooks/list":
		return table{"data": []table{{"cwd": ".", "hooks": codexHooks(config, path), "warnings": []any{}, "errors": []any{}}}}, nil
	}
	return s.codexWrite(q, config, path)
}

func (s *stand) codexWrite(q rpcRequest, config table, path string) (any, *rpcError) {
	var p struct {
		Edits []struct {
			KeyPath       string `json:"keyPath"`
			Value         any    `json:"value"`
			MergeStrategy string `json:"mergeStrategy"`
		} `json:"edits"`
		ExpectedVersion *string `json:"expectedVersion"`
	}
	if err := json.Unmarshal(q.Params, &p); err != nil {
		return nil, invalid("Invalid request: %v", err)
	}
	refuse := func(reason, format string, a ...any) (any, *rpcError) {
		e := invalid(format, a...)
		e.Data = table{"config_write_error_code": reason}
		return nil, e
	}
	if s.has("conflict", "app-server") || p.ExpectedVersion != nil && *p.ExpectedVersion != codexHash(config) {
		return refuse("configVersionConflict", "Configuration was modified since last read. Fetch latest version and retry.")
	}
	if s.has("refused", "app-server") {
		value, _ := json.Marshal(p.Edits)
		return refuse("configValidationError", "Invalid configuration: unknown variant `%s`, expected a boolean", value)
	}
	for _, edit := range p.Edits {
		setKey(config, splitKeyPath(edit.KeyPath), integers(edit.Value), edit.MergeStrategy == "upsert")
	}
	data, err := toml.Marshal(config)
	if err == nil {
		err = os.WriteFile(path, data, 0o600)
	}
	if err != nil {
		return nil, &rpcError{Code: -32603, Message: err.Error()}
	}
	answer := table{"status": "ok", "version": codexHash(config), "filePath": path, "overriddenMetadata": nil}
	if s.has("managed", "app-server") {
		// Codex's schema, not a recording: no managed Codex was run.
		answer["status"] = "okOverridden"
		answer["overriddenMetadata"] = table{"message": "Overridden by managed config", "effectiveValue": nil,
			"overridingLayer": table{"name": table{"type": "system", "file": "/etc/codex/config.toml"}, "version": codexHash(table{})}}
	}
	return answer, nil
}

// integers makes JSON's whole numbers TOML's integers.
func integers(v any) any {
	switch v := v.(type) {
	case float64:
		if v == math.Trunc(v) {
			return int64(v)
		}
	case []any:
		for i := range v {
			v[i] = integers(v[i])
		}
	case table:
		for k := range v {
			v[k] = integers(v[k])
		}
	}
	return v
}

// codexHash is a version of the configuration, or a hook's hash.
func codexHash(v any) string {
	data, _ := json.Marshal(v) // with sorted keys
	sum := sha256.Sum256(data)
	return "sha256:" + hex.EncodeToString(sum[:])
}

// redactHeaders hides what Codex hides: the header values of the exporters.
func redactHeaders(config table) {
	for _, exporter := range []string{"exporter", "trace_exporter", "metrics_exporter"} {
		for _, kind := range sub(sub(config, "otel"), exporter) {
			if kind, ok := kind.(table); ok {
				for name := range sub(kind, "headers") {
					sub(kind, "headers")[name] = "[redacted]"
				}
			}
		}
	}
}

var capital = regexp.MustCompile(`\B[A-Z]`)

// codexHooks lists the hooks of config.toml with their approval, which is in
// hooks.state under "<file>:<event>:<group>:<hook>".
func codexHooks(config table, path string) []table {
	list := []table{}
	hooks := sub(config, "hooks")
	for _, event := range slices.Sorted(maps.Keys(hooks)) {
		groups, _ := hooks[event].([]any)
		for i, group := range groups {
			group, _ := group.(table)
			handlers, _ := group["hooks"].([]any)
			for j, handler := range handlers {
				handler, _ := handler.(table)
				key := fmt.Sprintf("%s:%s:%d:%d", path, strings.ToLower(capital.ReplaceAllString(event, "_$0")), i, j)
				hash := codexHash(table{"event": event, "matcher": group["matcher"], "handler": handler})
				approval := sub(sub(hooks, "state"), key)
				trust := "untrusted"
				switch approval["trusted_hash"] {
				case nil:
				case hash:
					trust = "trusted"
				default:
					trust = "modified"
				}
				timeout := handler["timeout"]
				if timeout == nil {
					timeout = 600
				}
				list = append(list, table{
					"key": key, "eventName": strings.ToLower(event[:1]) + event[1:], "handlerType": handler["type"], "command": handler["command"],
					"matcher": group["matcher"], "timeoutSec": timeout, "sourcePath": path, "source": "user", "displayOrder": len(list),
					"enabled": approval["enabled"] != false, "isManaged": false, "currentHash": hash, "trustStatus": trust,
				})
			}
		}
	}
	return list
}

// splitKeyPath splits a dotted key whose parts may be quoted.
func splitKeyPath(path string) []string {
	var parts []string
	var part strings.Builder
	quoted := false
	for _, r := range path {
		switch {
		case r == '"':
			quoted = !quoted
		case r == '.' && !quoted:
			parts = append(parts, part.String())
			part.Reset()
		default:
			part.WriteRune(r)
		}
	}
	return append(parts, part.String())
}

// setKey sets a key, with nil removes it, and with merge lays a table over
// the one there.
func setKey(t table, path []string, value any, merge bool) {
	for _, key := range path[:len(path)-1] {
		next, ok := t[key].(table)
		if !ok {
			if value == nil {
				return
			}
			next = table{}
			t[key] = next
		}
		t = next
	}
	key := path[len(path)-1]
	old, wasTable := t[key].(table)
	added, isTable := value.(table)
	switch {
	case value == nil:
		delete(t, key)
	case merge && wasTable && isTable:
		for k, v := range added {
			setKey(old, []string{k}, v, true)
		}
	default:
		t[key] = value
	}
}
