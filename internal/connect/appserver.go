package connect

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strconv"
	"strings"
	"time"
)

// The conversation with `codex app-server`, through which Codex reads and
// changes its own configuration: JSON-RPC on stdin and stdout, one message
// per line. Nothing Codex says goes into an error or the output: an answer
// or an error's message can hold a token of the user's configuration.

const (
	// appServerTimeout bounds the whole conversation. Codex 0.180.0 answers
	// within two seconds; thirty covers a cold start on a slow disk, as the
	// limit of Claude Code's checks does.
	appServerTimeout = 30 * time.Second

	// appServerCloseWait is how long Codex gets to end once its stdin is
	// closed. It takes some 30 ms; one still there after five seconds is
	// killed, which loses nothing, since every answer has arrived.
	appServerCloseWait = 5 * time.Second
)

// SessionFunc starts an agent's CLI and gives its stdin and stdout to talk.
// When talk returns, stdin is closed and the CLI's end waited for. It
// returns talk's error, or ErrTimeout when the time ran out during talk.
// Call.Stdin is not used, and stderr is dropped.
type SessionFunc func(ctx context.Context, call Call, path string, args []string, talk func(in io.Writer, out io.Reader) error) error

// sessionIn is the SessionFunc that runs the CLI with env as its whole
// environment, nil being this process's own.
func sessionIn(env []string) SessionFunc {
	return func(ctx context.Context, call Call, path string, args []string, talk func(io.Writer, io.Reader) error) error {
		ctx, cancel := context.WithTimeout(ctx, call.Timeout)
		defer cancel()
		cmd := command(ctx, env, call, path, args...)
		in, err := cmd.StdinPipe()
		if err != nil {
			return err
		}
		// Not StdoutPipe: Wait ends this one too when a process that left
		// the group still holds the output, so talk never reads for ever.
		out, toOut := io.Pipe()
		cmd.Stdout = toOut
		if err := cmd.Start(); err != nil {
			return err
		}
		ended := make(chan struct{})
		go func() {
			defer close(ended)
			_ = cmd.Wait() // how it ended says nothing once talk is over
			_ = toOut.Close()
			endGroup(cmd)
		}()
		err = talk(in, out)
		expired := ctx.Err()
		_ = in.Close()
		defer time.AfterFunc(appServerCloseWait, cancel).Stop()
		_, _ = io.Copy(io.Discard, out)
		<-ended
		switch {
		case err == nil:
			return nil
		case errors.Is(expired, context.DeadlineExceeded):
			return fmt.Errorf("%w: %s", ErrTimeout, call.Timeout)
		case expired != nil:
			return expired
		}
		return err
	}
}

// question is one request and where its answer goes, nil to drop it.
type question struct {
	method string
	params any
	answer any
}

// refusal is an error Codex answered with.
type refusal struct {
	method string
	code   int
	// reason is Codex's word for a refused write: "configVersionConflict",
	// "configValidationError". "" for none.
	reason string
}

func (r *refusal) Error() string {
	why := "error " + strconv.Itoa(r.code)
	if r.reason != "" {
		why = r.reason
	}
	return fmt.Sprintf("`codex app-server` refused %s (%s); the reason it gives can quote your settings, so it is not shown here: start codex to see what is wrong with them", r.method, why)
}

// appServer is one conversation.
type appServer struct {
	in     io.Writer
	limit  *io.LimitedReader
	out    *bufio.Reader
	lastID int
}

func newAppServer(in io.Writer, out io.Reader) *appServer {
	limit := &io.LimitedReader{R: out, N: maxOutputBytes}
	return &appServer{in: in, limit: limit, out: bufio.NewReader(limit)}
}

// talkToCodex starts `codex app-server`, introduces itself as this version
// of flightdeck and calls talk with the Codex home the answers are about.
// A method Codex does not know is an ErrOutdated that names it.
func talkToCodex(ctx context.Context, session SessionFunc, path, version string, vars []string, talk func(s *appServer, home string) error) error {
	call := Call{Timeout: appServerTimeout, Vars: vars}
	err := session(ctx, call, path, []string{"app-server"}, func(in io.Writer, out io.Reader) error {
		s := newAppServer(in, out)
		var hello struct {
			CodexHome string `json:"codexHome"`
		}
		client := map[string]string{"name": "flightdeck", "title": "Flightdeck", "version": version}
		if err := s.ask(question{"initialize", map[string]any{"clientInfo": client}, &hello}); err != nil {
			return err
		}
		if hello.CodexHome == "" {
			return errors.New("`codex app-server` does not name its Codex home")
		}
		if err := s.write(message{Method: "initialized"}); err != nil {
			return err
		}
		return talk(s, hello.CodexHome)
	})
	if errors.Is(err, ErrTimeout) {
		return fmt.Errorf("`codex app-server` did not finish within %s: %w", appServerTimeout, ErrTimeout)
	}
	return err
}

// message is one line of the conversation, in either direction.
type message struct {
	ID     json.RawMessage `json:"id,omitempty"`
	Method string          `json:"method,omitempty"`
	Params any             `json:"params,omitempty"`
}

func (s *appServer) write(m message) error {
	line, err := json.Marshal(m)
	if err != nil {
		return err
	}
	if _, err := s.in.Write(append(line, '\n')); err != nil {
		return fmt.Errorf("`codex app-server` ended before it was asked %s", m.Method)
	}
	return nil
}

// ask sends the questions together and reads until each has its answer, in
// whatever order they come. The error is that of the first question, in the
// order given, that has one; the others are answered all the same.
func (s *appServer) ask(questions ...question) error {
	open := make(map[string]int, len(questions))
	for i, q := range questions {
		s.lastID++
		id := strconv.Itoa(s.lastID)
		open[id] = i
		if err := s.write(message{ID: json.RawMessage(id), Method: q.method, Params: q.params}); err != nil {
			return err
		}
	}
	failed := make([]error, len(questions))
	for len(open) > 0 {
		line, err := s.out.ReadBytes('\n')
		var m struct {
			ID     json.RawMessage `json:"id"`
			Method *string         `json:"method"`
			Result json.RawMessage `json:"result"`
			Error  *struct {
				Code    int    `json:"code"`
				Message string `json:"message"`
				// JSON-RPC allows any value here, so it is read apart: one
				// of another type must not lose the answer.
				Data json.RawMessage `json:"data"`
			} `json:"error"`
		}
		// A line with a method is a notification or a request of Codex's
		// own, whose ids are not ours.
		if json.Unmarshal(line, &m) == nil && m.Method == nil {
			if i, ours := open[string(bytes.TrimSpace(m.ID))]; ours {
				delete(open, string(bytes.TrimSpace(m.ID)))
				q := questions[i]
				switch {
				case m.Error == nil:
					failed[i] = q.read(m.Result)
				case unknownMethod(q.method, m.Error.Code, m.Error.Message):
					failed[i] = fmt.Errorf("%w: its app-server has no %s", ErrOutdated, q.method)
				default:
					var data struct {
						Reason string `json:"config_write_error_code"`
					}
					_ = json.Unmarshal(m.Error.Data, &data)
					failed[i] = &refusal{q.method, m.Error.Code, word(data.Reason)}
				}
			}
		}
		if err != nil && len(open) > 0 {
			return s.ended(questions, open)
		}
	}
	for _, err := range failed {
		if err != nil {
			return err
		}
	}
	return nil
}

// ended is the error of a conversation that stopped with questions open.
func (s *appServer) ended(questions []question, open map[string]int) error {
	first := len(questions)
	for _, i := range open {
		first = min(first, i)
	}
	if s.limit.N <= 0 {
		return fmt.Errorf("`codex app-server` answered with more than %d bytes before it answered %s", maxOutputBytes, questions[first].method)
	}
	return fmt.Errorf("`codex app-server` ended before it answered %s; start codex to see whether it runs", questions[first].method)
}

// read takes the answer. encoding/json's error can quote a value.
func (q question) read(result json.RawMessage) error {
	if q.answer == nil {
		return nil
	}
	if len(result) == 0 || json.Unmarshal(result, q.answer) != nil {
		return fmt.Errorf("`codex app-server` answered %s in a form this flightdeck does not know; a newer flightdeck may", q.method)
	}
	return nil
}

// methodNotFound is JSON-RPC's code for it. Codex up to 0.180.0 answers
// with -32600 and names the method.
const methodNotFound = -32601

// unknownMethod reports whether a refusal says that Codex has no such
// method. Its message for a wrong value in config.toml has the words
// "unknown variant" too, so the method has to be the one named.
func unknownMethod(method string, code int, text string) bool {
	return code == methodNotFound || strings.HasPrefix(text, "Invalid request: unknown variant `"+method+"`")
}

// word is s when it is one word of letters, as Codex's reasons are, else "".
func word(s string) string {
	const longest = 64 // twice the longest one Codex has
	if len(s) > longest || strings.Trim(s, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ") != "" {
		return ""
	}
	return s
}
