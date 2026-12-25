package connect

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"slices"
	"strconv"
	"strings"
	"sync"

	"github.com/flightdeckhq/flightdeck/internal/datadir"
)

// The exit statuses of `flightdeck connect`.
const (
	// ExitOK: connected, removed, nothing to do, or the listing.
	ExitOK = 0
	// ExitFailed: a step failed or timed out, or the question was
	// answered no.
	ExitFailed = 1
	// ExitUsage: an unknown agent or flag, a server or token refused.
	ExitUsage = 2
	// ExitNotFound: the agent is not on this machine.
	ExitNotFound = 3
	// ExitNeedsConfirmation: the plan carries a caution that only a yes
	// on a terminal accepts. --dry-run reports it with this status (the
	// installers' signal not to ask), and a connect refuses with it under
	// --yes or without a terminal.
	ExitNeedsConfirmation = 4
	// ExitOutdated: the agent is on this machine but too old for the
	// command (ErrOutdated). Found before planning, nothing changed; a
	// step its CLI refused as unknown exits with it too. Either way it
	// fails the same until the agent is updated, so the installers tell
	// the person to update it rather than to run the connect again.
	ExitOutdated = 5
)

// The states `--detected` prints, in its second field. An installer is
// fetched fresh for every install (curl | sh, irm | iex), so it is never
// older than this binary: it must read the lines of an older binary,
// pinned with VERSION, which prints only connected and not-connected, and
// it treats a state it does not know as not-connected. A new state is
// added for the installers that know it, never in place of these.
const (
	stateConnected    = "connected"
	stateNotConnected = "not-connected"
	// stateOutdated: found, too old to connect (Detection.Outdated); the
	// installers ask nothing and print the hint to update it.
	stateOutdated = "outdated"
	// fieldPreview is the fourth field of an agent whose integration is a
	// preview. Every other line has three.
	fieldPreview = "preview"
)

// IO is what one run of the command reads and writes.
type IO struct {
	// Registry is the connectors the command knows.
	Registry Registry
	// Getenv reads a variable ("" when unset): FLIGHTDECK_TOKEN and those
	// of readShell.
	Getenv func(string) string
	Stdin  io.Reader
	Stdout io.Writer
	Stderr io.Writer
	// Interactive is true when stdin and stdout are a terminal: the
	// command then asks before it changes anything, unless --yes.
	Interactive bool
	// Version is this binary's version, which a connector writes into the
	// file it saves.
	Version string
	// Answers reports whether a Flightdeck answers at a server on this
	// machine; nil is the health check of the binary (flightdeckAnswers).
	Answers AnswersFunc
}

// Main runs `flightdeck connect` with args (the words after "connect")
// and returns the exit status.
func Main(ctx context.Context, args []string, rt IO) int {
	fs := flag.NewFlagSet("flightdeck connect", flag.ContinueOnError)
	fs.SetOutput(rt.Stderr)
	server := fs.String("server", "", "the Flightdeck server to report to: its URL (https://flightdeck.example.com) or the ingestion URL its start-up block prints")
	tokenFile := fs.String("token-file", "", "a file holding the server's access token (default: $FLIGHTDECK_TOKEN); used with --server")
	port := fs.String("port", "", "short for --server http://localhost:<`port`>: the flightdeck that flightdeck --port <port> runs on this machine")
	dataDir := fs.String("data-dir", "", "the data `dir` of the flightdeck running on this machine, looked in when neither --server nor --port is given "+
		"(default: $FLIGHTDECK_DATA_DIR, else "+datadir.Default()+", as the server uses)")
	remove := fs.Bool("remove", false, "disconnect the agent: remove what connecting it installed")
	var yes bool
	fs.BoolVar(&yes, "yes", false, "do not ask before changing anything")
	fs.BoolVar(&yes, "y", false, "shorthand for --yes")
	detected := fs.Bool("detected", false, "print one line per agent found on this machine: id, connected, not-connected or outdated, name and, for a preview, the word preview, separated by tabs (for scripts)")
	dryRun := fs.Bool("dry-run", false, "print what connecting (or with --remove, disconnecting) would change and what the integration records, and change nothing")
	enforce := fs.Bool("enforce", false, "let Flightdeck stop the agent and hold it to token budgets (saved; off until turned on)")
	noEnforce := fs.Bool("no-enforce", false, "turn that off again")
	capture := fs.Bool("capture", false, "record content: prompts, answers, tool inputs and results (saved; on until turned off)")
	noCapture := fs.Bool("no-capture", false, "keep content back; tokens, models and tool names are still recorded")
	billing := fs.String("billing-mode", "", "how the agent's calls are paid for, when it cannot tell: `mode` is "+strings.Join(billingModes, ", ")+" (saved)")
	fs.Usage = func() { usage(rt.Stderr, rt.Registry, fs) }

	// Flags may come before or after the agent's id.
	var positional []string
	rest := args
	for {
		if err := fs.Parse(rest); err != nil {
			if errors.Is(err, flag.ErrHelp) {
				return ExitOK
			}
			return ExitUsage
		}
		if fs.NArg() == 0 {
			break
		}
		positional = append(positional, fs.Arg(0))
		rest = fs.Args()[1:]
	}
	given := map[string]bool{}
	fs.Visit(func(f *flag.Flag) { given[f.Name] = true })
	fail := func(format string, a ...any) int {
		_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect: "+format+"\n", a...)
		return ExitUsage
	}

	if len(positional) > 1 {
		return fail("one agent at a time, got %q; see flightdeck connect --help", strings.Join(positional, " "))
	}
	if *detected {
		if len(positional) > 0 || len(given) > 1 {
			return fail("--detected takes no agent and no other flag")
		}
		printDetected(ctx, rt)
		return ExitOK
	}
	answers := rt.Answers
	if answers == nil {
		answers = flightdeckAnswers
	}
	dir := *dataDir
	switch {
	case given["data-dir"] && strings.TrimSpace(dir) == "":
		return fail("--data-dir is empty; give the data dir the server runs with, or leave it out for the default")
	case !given["data-dir"] && rt.Getenv != nil && rt.Getenv("FLIGHTDECK_DATA_DIR") != "":
		dir = rt.Getenv("FLIGHTDECK_DATA_DIR")
	case !given["data-dir"]:
		dir = datadir.Default()
	}
	if len(positional) == 0 {
		if len(given) > 0 && (len(given) > 1 || !given["data-dir"]) {
			return fail("name the agent: flightdeck connect <agent> [flags]; the agents are %s", strings.Join(rt.Registry.IDs(), ", "))
		}
		printList(ctx, rt, dir, answers)
		return ExitOK
	}
	c, ok := rt.Registry.Lookup(positional[0])
	if !ok {
		return fail("no agent named %q; the agents are %s (flightdeck connect lists them)", positional[0], strings.Join(rt.Registry.IDs(), ", "))
	}
	asked := Choices{Billing: *billing}
	for _, pair := range []struct {
		name    string
		on, off *bool
		choice  **bool
	}{{"enforce", enforce, noEnforce, &asked.Enforce}, {"capture", capture, noCapture, &asked.Capture}} {
		switch onGiven, offGiven := given[pair.name], given["no-"+pair.name]; {
		case onGiven && offGiven:
			return fail("--%s and --no-%s were both given; give one of them", pair.name, pair.name)
		case onGiven:
			*pair.choice = pair.on
		case offGiven:
			value := !*pair.off
			*pair.choice = &value
		}
	}
	if given["billing-mode"] && !slices.Contains(billingModes, *billing) {
		return fail("--billing-mode takes one of %s", strings.Join(billingModes, ", "))
	}
	if *remove {
		if given["server"] || given["port"] || given["token-file"] {
			return fail("--remove takes no --server, --port or --token-file")
		}
		if asked != (Choices{}) {
			return fail("--remove takes no --enforce, --capture or --billing-mode: what was saved goes with the integration")
		}
		plan, err := c.PlanDisconnect(ctx)
		if err != nil {
			return report(rt, c, err)
		}
		title := "Disconnect " + c.Name() + " from Flightdeck"
		if *dryRun {
			plan.Describe(rt.Stdout, title)
			return dryRunStatus(plan)
		}
		if len(plan.Steps) > 0 && !rt.Interactive && !yes {
			// Removing is not what a script that installs runs by
			// accident: without a person to ask, it must say --yes.
			_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect %s --remove: there is no terminal to confirm on, so --remove needs --yes; nothing changed\n", c.ID())
			return ExitUsage
		}
		return run(ctx, rt, c, plan, yes, title, false)
	}

	if given["port"] {
		if given["server"] {
			return fail("--port and --server were both given; --port <port> is short for --server http://localhost:<port>, so give one of them")
		}
		// Surrounding white space goes, as the server's --port drops it.
		p := strings.TrimSpace(*port)
		n, err := strconv.Atoi(p)
		if err != nil || strings.Trim(p, "0123456789") != "" || n < 1 || n > 65535 {
			return fail("--port takes a port number from 1 to 65535, the one flightdeck serves on: for example --port 4100")
		}
		*server, given["server"] = "http://localhost:"+strconv.Itoa(n), true
	}
	choices, err := checkChoices(c, asked)
	if err != nil {
		return report(rt, c, err)
	}
	getenv := rt.Getenv
	if getenv == nil {
		getenv = func(string) string { return "" }
	}
	target := Target{Choices: choices, Shell: readShell(getenv, rt.Version)}
	var choice serverChoice
	if given["server"] {
		s, local, err := CheckServer(*server)
		if err != nil {
			return report(rt, c, err)
		}
		target.Server, target.Local = s, local
		if !local && strings.HasPrefix(strings.ToLower(s), "http://") {
			_, _ = fmt.Fprintf(rt.Stderr, "warning: %s is plain http:// and not this machine: the token and the sessions travel unencrypted; use https:// across a network\n", s)
		}
		token, source := "", "FLIGHTDECK_TOKEN"
		if given["token-file"] {
			source = "--token-file"
			if token, err = ReadTokenFile(*tokenFile); err != nil {
				return report(rt, c, err)
			}
			if warning := TokenFileWarning(*tokenFile); warning != "" {
				_, _ = fmt.Fprintln(rt.Stderr, warning)
			}
		} else {
			token = strings.TrimSpace(getenv("FLIGHTDECK_TOKEN"))
		}
		if token != "" {
			if err := CheckToken(token); err != nil {
				return report(rt, c, fmt.Errorf("%s: %w", source, err))
			}
			if token == DevToken && !local {
				return report(rt, c, usageError("%s holds the development token %s, which only a server on this machine accepts; "+
					"give the access token of %s", source, DevToken, s))
			}
			target.Token = token
		}
		target.Shell.API = strings.TrimSpace(getenv(apiVar))
	} else if given["token-file"] {
		return fail("--token-file goes with --server: the token belongs to the server it was minted on")
	} else {
		// No server named: the flightdeck running on this machine, chosen
		// from the status the plan reads, and only for an agent the
		// connector can connect.
		target.Choose = func(ctx context.Context, st Status) Target {
			choice = chooseServer(ctx, c, st, dir, answers)
			chosen := choice.target
			chosen.Choices, chosen.Shell = target.Choices, target.Shell
			return chosen
		}
	}
	plan, err := c.PlanConnect(ctx, target)
	if err != nil {
		return report(rt, c, err)
	}
	for _, warning := range plan.Warnings {
		_, _ = fmt.Fprintf(rt.Stderr, "warning: %s\n", warning)
	}
	if given["server"] {
		// The server named is probed only once the agent can be connected.
		choice = idleChoice(ctx, target, target.Server, answers)
	}
	choice.annotate(&plan)
	title := "Connect " + c.Name() + " to Flightdeck"
	if *dryRun {
		plan.Describe(rt.Stdout, title)
		return dryRunStatus(plan)
	}
	return run(ctx, rt, c, plan, yes, title, true)
}

// dryRunStatus is --dry-run's exit status: ExitNeedsConfirmation when
// applying the plan needs a person's yes on a terminal, ExitOK otherwise.
func dryRunStatus(plan Plan) int {
	if len(plan.Steps) > 0 && plan.Caution != "" {
		return ExitNeedsConfirmation
	}
	return ExitOK
}

// run asks, when it may, then applies the plan. A plan with a caution
// is applied only after a yes on a terminal: --yes does not count, and
// without a terminal the plan is refused.
func run(ctx context.Context, rt IO, c Connector, plan Plan, yes bool, title string, defaultYes bool) int {
	if len(plan.Steps) > 0 && plan.Caution != "" && (!rt.Interactive || yes) {
		_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect %s: %s; nothing changed\n", c.ID(), plan.Caution)
		return ExitNeedsConfirmation
	}
	if len(plan.Steps) > 0 && rt.Interactive && !yes {
		plan.Describe(rt.Stdout, title)
		// A caution is answered no unless the person says yes.
		if !ask(rt, defaultYes && plan.Caution == "") {
			_, _ = fmt.Fprintln(rt.Stdout, "Nothing changed.")
			return ExitFailed
		}
	}
	err := plan.Apply(ctx, func(line string) { _, _ = fmt.Fprintln(rt.Stdout, line) })
	if err != nil {
		return report(rt, c, err)
	}
	return ExitOK
}

// ask reads a yes or no from stdin. An empty answer is the default; an
// unreadable one is no.
func ask(rt IO, defaultYes bool) bool {
	prompt := "Continue? [y/N] "
	if defaultYes {
		prompt = "Continue? [Y/n] "
	}
	_, _ = fmt.Fprint(rt.Stdout, prompt)
	line, err := bufio.NewReader(rt.Stdin).ReadString('\n')
	if err != nil && line == "" {
		_, _ = fmt.Fprintln(rt.Stdout)
		return false
	}
	switch strings.ToLower(strings.TrimSpace(line)) {
	case "":
		return defaultYes
	case "y", "yes":
		return true
	default:
		return false
	}
}

// report prints err as one line and returns its exit status.
func report(rt IO, c Connector, err error) int {
	var elsewhere elsewhereError
	switch {
	case errors.As(err, &elsewhere):
		_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect %s: %s is %s\n", c.ID(), c.Name(), elsewhere)
		return ExitNotFound
	case errors.Is(err, ErrNotFound):
		_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect %s: %s is not on this machine (%s); install it, then run flightdeck connect %s again\n",
			c.ID(), c.Name(), errorText(err), c.ID())
		return ExitNotFound
	case errors.Is(err, ErrUsage):
		_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect %s: %s\n", c.ID(), errorText(err))
		return ExitUsage
	case errors.Is(err, ErrOutdated):
		_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect %s: %s\n", c.ID(), errorText(err))
		return ExitOutdated
	default:
		_, _ = fmt.Fprintf(rt.Stderr, "flightdeck connect %s: %s\n", c.ID(), errorText(err))
		return ExitFailed
	}
}

// errorText is err's message without the text of the sentinel it wraps
// ("usage: ", "agent too old to connect: "), which says nothing to a
// person: the exit status carries it.
func errorText(err error) string {
	text := err.Error()
	for _, sentinel := range []error{ErrNotFound, ErrUsage, ErrOutdated} {
		if errors.Is(err, sentinel) {
			text = strings.Replace(text, sentinel.Error()+": ", "", 1)
		}
	}
	return text
}

// reading is what one connector answered: its agent, and its status when
// that was read.
type reading struct {
	det    Detection
	detErr error
	// asked is true when Status was called: for an agent that is found,
	// and, by a connector that reads files, for one that is gone.
	asked bool
	st    Status
	stErr error
	// noAnswer is unansweredNote's line for a connected agent, "" for
	// none or when it was not asked for.
	noAnswer string
}

// leftBehind reports whether an agent that was not found left something
// of the integration on this machine, or something that cannot be read.
func (r reading) leftBehind() bool {
	return !r.det.Found && r.asked && (r.st.Installed || r.stErr != nil)
}

// readAgents asks every connector of reg side by side and returns the
// answers in reg's order: each starts its agent's command, which takes
// up to a second or more, and one that hangs costs its own timeout and
// not the sum. note, when not nil, is unansweredNote for the listing,
// which may wait for a server.
func readAgents(ctx context.Context, reg Registry, note func(Connector, Status) string) []reading {
	readings := make([]reading, len(reg))
	var wg sync.WaitGroup
	for i, c := range reg {
		wg.Go(func() {
			r := &readings[i]
			if r.det, r.detErr = c.Detect(ctx); r.detErr != nil {
				return
			}
			if r.asked = r.det.Found || !c.Traits().StatusRunsCLI; !r.asked {
				return
			}
			r.st, r.stErr = c.Status(ctx)
			if note != nil && r.det.Found && r.stErr == nil && r.st.Connected() && !r.st.ServerUnknown {
				r.noAnswer = note(c, r.st)
			}
		})
	}
	wg.Wait()
	return readings
}

// printDetected is the installers' query: one tab-separated line per
// agent found, id, state and name, and for a preview a fourth field that
// says so. Fields may be added at the end of a line, never reordered.
func printDetected(ctx context.Context, rt IO) {
	for i, r := range readAgents(ctx, rt.Registry, nil) {
		c := rt.Registry[i]
		if r.detErr != nil || !r.det.Found {
			continue
		}
		// An outdated agent whose integration is installed and turned on
		// (from inside it) is connected: there is nothing to do for it.
		state := stateNotConnected
		if r.stErr == nil && r.st.Connected() {
			state = stateConnected
		} else if r.det.Outdated != "" {
			state = stateOutdated
		}
		line := c.ID() + "\t" + state + "\t" + c.Name()
		if c.Traits().Preview != "" {
			line += "\t" + fieldPreview
		}
		_, _ = fmt.Fprintln(rt.Stdout, line)
	}
}

// label is the agent as the listing names it: "Claude Code
// (claude-code)", "Cursor (cursor, preview)".
func label(c Connector) string {
	if c.Traits().Preview != "" {
		return fmt.Sprintf("%s (%s, preview)", c.Name(), c.ID())
	}
	return fmt.Sprintf("%s (%s)", c.Name(), c.ID())
}

// printList is `flightdeck connect` with no agent: every connector, what
// was found and whether it is connected, and for one connected to a
// server on this machine where nothing answers, what to do about it. The
// agents that are not here and left nothing share the last line.
func printList(ctx context.Context, rt IO, dataDir string, answers AnswersFunc) {
	w := rt.Stdout
	_, _ = fmt.Fprintln(w, "Coding agents flightdeck connect can connect:")
	readings := readAgents(ctx, rt.Registry, func(c Connector, st Status) string {
		return unansweredNote(ctx, c, st, dataDir, answers)
	})
	var absent []string
	for i, r := range readings {
		c := rt.Registry[i]
		if r.detErr == nil && !r.det.Found && r.det.Elsewhere == "" && !r.leftBehind() {
			absent = append(absent, label(c))
			continue
		}
		_, _ = fmt.Fprintf(w, "\n  %s\n", label(c))
		printAgent(w, c, r)
	}
	if len(absent) > 0 {
		_, _ = fmt.Fprintf(w, "\n  Not found here: %s\n", strings.Join(absent, ", "))
	}
	_, _ = fmt.Fprintln(w, "\nflightdeck connect <agent> connects one, --remove disconnects it; flightdeck connect --help has the flags.")
}

// printAgent writes the lines of one agent's block in the listing.
func printAgent(w io.Writer, c Connector, r reading) {
	line := func(label, format string, a ...any) {
		_, _ = fmt.Fprintf(w, "    %-14s "+format+"\n", append([]any{label}, a...)...)
	}
	det, st := r.det, r.st
	switch {
	case r.detErr != nil:
		line("found", "%s, but it does not answer: %v", det.Path, r.detErr)
		return
	case !det.Found:
		if det.Elsewhere != "" {
			line("elsewhere", "%s", det.Elsewhere)
		} else {
			line("not found", "%s", det.Missing)
		}
		switch {
		case r.stErr != nil:
			line("status unknown", "%s", errorText(r.stErr))
		case st.Installed:
			line("left behind", "%s", leftBehindText(c, st))
		}
		return
	}
	line("found", "%s at %s", det.Version, det.Path)
	switch {
	case r.stErr == nil && st.Connected() && st.ServerUnknown:
		line("connected", "%s; this version of %s cannot show the server it reports to: update %s to see or change it",
			integration(st), c.Name(), c.Name())
	case det.Outdated != "" && det.OutdatedTurnOn != "" && r.stErr == nil && st.Installed && !st.Enabled:
		line("turned off", "%s", det.OutdatedTurnOn)
	case det.Outdated != "" && (r.stErr != nil || !st.Connected()):
		line("too old", "%s", det.Outdated)
	case r.stErr != nil:
		line("status unknown", "%s", errorText(r.stErr))
	case st.Connected():
		token := "no token saved"
		if st.TokenSaved {
			token = "a token saved"
		}
		line("connected", "%s, reporting to %s, %s%s", integration(st), describeServer(st.Server), token, choicesText(st))
		if r.noAnswer != "" {
			line("no answer", "%s", r.noAnswer)
		}
		if st.Note != "" {
			line("to do", "%s", st.Note)
		}
		if st.Update != "" {
			line("update due", "%s; flightdeck connect %s installs it", st.Update, c.ID())
		}
	case st.Installed:
		line("turned off", "%s", st.TurnOn)
	default:
		line("not connected", "connect it with: flightdeck connect %s", c.ID())
	}
}

// integration is what is installed, with its version when it has one.
func integration(st Status) string {
	if st.Version == "" {
		return st.Integration
	}
	return st.Integration + " " + st.Version
}

// choicesText is the end of the listing's connected line: the saved
// choices of an integration that reports them. Content is the rule, so
// only its absence is said.
func choicesText(st Status) string {
	text := ""
	if st.Enforcement != nil {
		text = ", stops off"
		if *st.Enforcement {
			text = ", stops on"
		}
	}
	if st.Capture != nil && !*st.Capture {
		text += ", content kept back"
	}
	return text
}

// leftBehindText says what is left of the integration of an agent that
// is gone, where, and how to take it out.
func leftBehindText(c Connector, st Status) string {
	is, it := "is", "it"
	if strings.HasSuffix(st.Integration, "hooks") {
		is, it = "are", "them"
	}
	return fmt.Sprintf("Flightdeck's %s %s still in %s; take %s out with: flightdeck connect %s --remove",
		st.Integration, is, st.Location, it, c.ID())
}

func usage(w io.Writer, reg Registry, fs *flag.FlagSet) {
	agents := make([]string, 0, len(reg))
	for _, c := range reg {
		agents = append(agents, fmt.Sprintf("%s (%s)", c.ID(), c.Name()))
	}
	_, _ = fmt.Fprintf(w, `Usage: flightdeck connect                       list the coding agents and whether each is connected
       flightdeck connect <agent> [flags]        connect one to Flightdeck
       flightdeck connect <agent> --enforce      let Flightdeck stop the agent and hold it to token budgets
       flightdeck connect <agent> --remove       disconnect it
       flightdeck connect --detected             one line per agent found, for scripts

Agents: %s

Without --server, a new connection reports to the flightdeck running on this
machine, found through its data dir (--data-dir, else $FLIGHTDECK_DATA_DIR, else
the server's default), or with none running to the local server (%s, with
the development token). An existing one keeps its server, unless that is an address
on this machine where nothing answers while a flightdeck runs here at another: the
plan then points it there. --port N is short for --server http://localhost:N. The
server read is the one saved in the integration; a FLIGHTDECK_SERVER in the agent's
own environment overrides it there and is not seen here. With --server, the token
is read from --token-file, else from FLIGHTDECK_TOKEN; no flag takes the token
itself, since a command line is visible to every user of the machine.

--enforce, --capture and --billing-mode are saved with the agent, and one that is
not given keeps what was saved. Claude Code's plugin has no option for the last
two: --no-capture and --billing-mode are refused for it, and the message names the
variable to set where Claude Code starts. FLIGHTDECK_ENFORCEMENT in its environment
overrides --enforce.

On a terminal the command lists what it will change and asks first; --yes skips
that. Without a terminal, connecting goes ahead (a script asked for it) and
--remove needs --yes. A plugin from a marketplace other than
github.com/flightdeckhq/flightdeck is installed only after a yes on a terminal.
--dry-run prints the changes and what the integration records, and changes nothing.

An agent too old for this command is listed with what to do instead, and
connecting it changes nothing and exits 5, except that one connected from inside
it, with no --server or --port, is already connected (exit 0); --remove works on
it as on a current one.

Exit status: 0 connected, removed or nothing to do; 1 a step failed or the answer
was no; 2 a usage error; 3 the agent is not on this machine; 4 the plan needs a yes
on a terminal (--dry-run reports it, and a connect under --yes or without a
terminal refuses with it); 5 the agent is too old for what was asked: update it,
then run the command again.

Flags:
`, strings.Join(agents, ", "), DefaultServer)
	fs.PrintDefaults()
}
