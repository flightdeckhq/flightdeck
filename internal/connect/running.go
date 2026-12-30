package connect

import (
	"context"
	"fmt"
	"net"
	"net/netip"
	"net/url"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/flightdeckhq/flightdeck/internal/agentfiles"
	"github.com/flightdeckhq/flightdeck/internal/datadir"
	"github.com/flightdeckhq/flightdeck/internal/health"
)

// The Flightdeck running on this machine, as `flightdeck connect` finds
// it through the instance file of a data dir, and the rules the command
// and the server's start-up check of the agents share: which server
// values are a server on this machine, which one is a given instance,
// and the commands that point an agent at one or start one.

// AnswersFunc reports whether a Flightdeck answers at server, a server
// value as an agent saves it ("" is DefaultServer).
type AnswersFunc func(ctx context.Context, server string) bool

// flightdeckAnswers is the AnswersFunc of the binary: the check
// `flightdeck health` makes, both health routes answering with their
// service's body, sent only to an http:// server on this machine. Any
// other value is false without a request: a server beyond this machine
// is never probed. The probe carries no token.
func flightdeckAnswers(ctx context.Context, server string) bool {
	target, ok := probeTarget(server)
	if !ok {
		return false
	}
	ctx, cancel := context.WithTimeout(ctx, health.Timeout)
	defer cancel()
	_, err := health.Check(ctx, target)
	return err == nil
}

// localServer is a server value that names a plain http:// server on
// this machine's loopback.
type localServer struct {
	// host is "localhost", or a loopback IP address without brackets.
	host string
	// port is the port in decimal, 80 when the value names none.
	port string
	// path is what follows the address, "" for none, after the one
	// server address rule (agentfiles.ServerBase) dropped a final /ingest.
	path string
}

// parseLocal reads server ("" is DefaultServer) as an http:// server on
// this machine. ok is false for anything else: a server beyond this
// machine, and an https:// one on it, which someone set up on purpose
// (a TLS proxy) and which no flightdeck on loopback serves.
func parseLocal(server string) (localServer, bool) {
	if strings.TrimSpace(server) == "" {
		server = DefaultServer
	}
	u, err := url.Parse(agentfiles.ServerBase(server))
	if err != nil || u.Scheme != "http" || u.Opaque != "" {
		return localServer{}, false
	}
	host := u.Hostname()
	if !isLoopbackHost(host) {
		return localServer{}, false
	}
	if strings.EqualFold(strings.TrimSuffix(host, "."), "localhost") {
		host = "localhost"
	}
	port := 80
	if p := u.Port(); p != "" {
		if port, err = strconv.Atoi(p); err != nil || port < 1 || port > 65535 {
			return localServer{}, false
		}
	}
	return localServer{host: host, port: strconv.Itoa(port), path: u.Path}, true
}

// defaultPort is the port of DefaultServer, the one `flightdeck` serves
// with no flag.
var defaultPort = func() string {
	l, _ := parseLocal(DefaultServer)
	return l.port
}()

// probeTarget is where flightdeckAnswers sends the health check for
// server: the loopback address itself, so the probe never leaves this
// machine. localhost is probed as 127.0.0.1 (localHost), the address a
// stock system resolves it to and the plugin reaches.
func probeTarget(server string) (health.Target, bool) {
	l, ok := parseLocal(server)
	if !ok {
		return health.Target{}, false
	}
	host := l.host
	if host == "localhost" {
		host = localHost.String()
	}
	return health.Target{Base: "http://" + net.JoinHostPort(host, l.port) + l.path}, true
}

// localHost is the address localhost names in these rules: 127.0.0.1.
// It is what a stock system resolves localhost to (on Linux, WSL and
// macOS never to another 127.x address, and often not to ::1 either),
// and the address `flightdeck --port` listens on, whose server is
// therefore http://localhost:<port> (serverFor). A listen on ::1 or
// another 127.x address is that address, not localhost.
var localHost = netip.MustParseAddr("127.0.0.1")

// serverFor returns the server value an agent is given for an instance
// listening on listen, a loopback IP address and port: what its
// start-up block prints, http://localhost:<port>, for 127.0.0.1, and
// the address itself for another loopback address. ok is false for an
// address that is not a loopback IP address with a port.
func serverFor(listen string) (string, bool) {
	addr, port, ok := loopbackListen(listen)
	if !ok {
		return "", false
	}
	if addr == localHost {
		return "http://localhost:" + port, true
	}
	return "http://" + net.JoinHostPort(addr.String(), port), true
}

// loopbackListen splits a listen address into its loopback IP address,
// unmapped and without a zone, and its port in decimal.
func loopbackListen(listen string) (netip.Addr, string, bool) {
	host, port, err := net.SplitHostPort(listen)
	if err != nil {
		return netip.Addr{}, "", false
	}
	addr, err := netip.ParseAddr(host)
	if err != nil || addr.Zone() != "" || !addr.Unmap().IsLoopback() {
		return netip.Addr{}, "", false
	}
	n, err := strconv.Atoi(port)
	if err != nil || n < 1 || n > 65535 {
		return netip.Addr{}, "", false
	}
	return addr.Unmap(), strconv.Itoa(n), true
}

// reportsHere reports whether server, an agent's saved server ("" is
// DefaultServer), names the instance listening on listen: an http://
// value with no path and the instance's port, whose host is the listen
// address, localhost standing for 127.0.0.1 alone (localHost), the
// inverse of serverFor.
func reportsHere(server, listen string) bool {
	l, ok := parseLocal(server)
	if !ok || l.path != "" {
		return false
	}
	addr, port, ok := loopbackListen(listen)
	if !ok || port != l.port {
		return false
	}
	if l.host == "localhost" {
		return addr == localHost
	}
	saved, err := netip.ParseAddr(l.host)
	return err == nil && saved.Unmap() == addr
}

// connectCommand is the command that connects the agent id to server,
// an http:// server on this machine: --port for the default host, the
// short form of --server http://localhost:<port>.
func connectCommand(id, server string) string {
	if l, ok := parseLocal(server); ok && l.path == "" && (l.host == "localhost" || l.host == "127.0.0.1") {
		return "flightdeck connect " + id + " --port " + l.port
	}
	return "flightdeck connect " + id + " --server " + printable(server)
}

// startCommand is the command that starts a flightdeck at l.
func startCommand(l localServer) string {
	switch {
	case (l.host == "localhost" || l.host == "127.0.0.1") && l.port == defaultPort:
		return "flightdeck"
	case l.host == "localhost" || l.host == "127.0.0.1":
		return "flightdeck --port " + l.port
	}
	return "flightdeck --listen " + net.JoinHostPort(l.host, l.port)
}

// idleNote is the line that says no Flightdeck answers at server yet,
// an http:// server on this machine, and how to start one there. A
// server with a path is behind something else (a proxy) that no
// command of this binary starts.
func idleNote(server string) string {
	where := printable(server)
	if strings.TrimSpace(server) == "" {
		where = DefaultServer
	}
	l, _ := parseLocal(server)
	if l.path != "" {
		return fmt.Sprintf("No Flightdeck answers at %s yet; sessions are recorded once one does.", where)
	}
	return fmt.Sprintf("No Flightdeck answers at %s yet: start it with `%s`, and sessions are recorded from then on.", where, startCommand(l))
}

// runningServer is the Flightdeck found running on this machine.
type runningServer struct {
	// Server is the server value an agent is given for it (serverFor).
	Server string
	// Listen is the address it listens on, as its instance file says.
	Listen string
	// DataDir is the data dir whose instance file named it, absolute.
	DataDir string
}

// findRunning returns the instance that dataDir's instance file names,
// when every check holds: the file is one (datadir.ReadInstance), its
// address is a loopback IP address with a port, its process is alive
// and a Flightdeck answers at that very address. A file an instance
// killed earlier left, whose process is gone or whose port something
// else holds now, finds nothing. Nothing is created and no other
// address is probed.
func findRunning(ctx context.Context, dataDir string, answers AnswersFunc) (runningServer, bool) {
	abs, err := filepath.Abs(dataDir)
	if err != nil {
		return runningServer{}, false
	}
	inst, err := datadir.ReadInstance(abs)
	if err != nil {
		return runningServer{}, false
	}
	server, ok := serverFor(inst.Listen)
	if !ok || !processAlive(inst.PID) || !answers(ctx, "http://"+inst.Listen) {
		return runningServer{}, false
	}
	return runningServer{Server: server, Listen: inst.Listen, DataDir: abs}, true
}

// serverChoice is the server a connect without --server or --port
// reports to, with the lines that say why.
type serverChoice struct {
	target Target
	// why says why the plan points the agent at a server it would not
	// report to otherwise: the instance found running. It is shown with
	// the plan.
	why string
	// found names that instance and the data dir it was found in. It
	// follows the closing line, so a run without the plan shown (--yes,
	// an installer) says where the address came from.
	found string
	// idle says that no Flightdeck answers at the server the agent is
	// to report to, and how to start one (idleNote). It is shown with
	// the plan and after it.
	idle string
}

// chooseServer decides where c reports when the command names no
// server: a new connection reports to the Flightdeck running on this
// machine (findRunning in dataDir), else to the default; an existing
// one keeps its server, unless that is an http:// server on this
// machine where nothing answers while an instance runs here at another
// address. A server beyond this machine, or an https:// one, is kept
// and not probed. st is the status the connector's PlanConnect read
// (Target.Choose): an agent it cannot connect, or whose status it
// cannot read, is refused before, so nothing is chosen or probed for
// one.
func chooseServer(ctx context.Context, c Connector, st Status, dataDir string, answers AnswersFunc) serverChoice {
	if st.Installed {
		// A server kept as it is reads no data dir: one beyond this
		// machine or https://, or one on it that answers.
		if _, local := parseLocal(st.Server); !local || answers(ctx, st.Server) {
			return serverChoice{}
		}
	}
	inst, found := findRunning(ctx, dataDir, answers)
	where := fmt.Sprintf("%s is the Flightdeck running on this machine (data dir %s).", inst.Server, inst.DataDir)
	switch {
	case !st.Installed && found && agentfiles.SameServer(inst.Server, DefaultServer):
		// The integration's default: nothing to save.
		return serverChoice{}
	case !st.Installed && found:
		return serverChoice{target: Target{Server: inst.Server, Local: true}, why: where, found: where}
	case !st.Installed:
		return idleChoice(ctx, Target{}, "", answers)
	case found && !reportsHere(st.Server, inst.Listen):
		return serverChoice{
			target: Target{Server: inst.Server, Local: true},
			why: fmt.Sprintf("%s reports to %s, where no Flightdeck answers; %s",
				c.Name(), describeServer(st.Server), where),
			found: where,
		}
	}
	return serverChoice{idle: idleNote(st.Server)}
}

// idleChoice is target with the idle note when server is an http://
// server on this machine where no Flightdeck answers.
func idleChoice(ctx context.Context, target Target, server string, answers AnswersFunc) serverChoice {
	choice := serverChoice{target: target}
	if _, local := parseLocal(server); local && !answers(ctx, server) {
		choice.idle = idleNote(server)
	}
	return choice
}

// annotate adds the choice's lines to the plan: why it reports where it
// does before the plan's notice; the instance found after the line that
// closes the run; the idle note after the notice and after the line
// that closes the run.
func (s serverChoice) annotate(p *Plan) {
	p.Notice = joinLines(s.why, p.Notice, s.idle)
	p.Unchanged = joinLines(p.Unchanged, s.idle)
	p.Done = joinLines(p.Done, s.found, s.idle)
}

// joinLines joins the lines that are not empty.
func joinLines(lines ...string) string {
	var kept []string
	for _, line := range lines {
		if line != "" {
			kept = append(kept, line)
		}
	}
	return strings.Join(kept, "\n")
}

// CheckReporting is the server's start-up check of the coding agents:
// for each agent found and connected whose integration reports to an
// http:// server on this machine that is not the instance listening on
// listen, one line that names both and the command that connects it
// here. An agent that is not found, not connected, connected here, or
// connected to a server beyond this machine or an https:// one has no
// line. A connector that reads files (Traits.StatusRunsCLI false) is
// asked for its status alone, so nothing is started for it, and can have
// two more lines: an update that is due, which comes before the line on
// where it reports when both apply, and an integration that is off, which
// stands alone, since it is off only when something it needs is gone.
// Claude Code's plugin is off because its user turned it off, and has
// none. The errors of the agents' commands are returned apart, for a
// debug log; a cancelled ctx ends the check, and its commands with it.
func CheckReporting(ctx context.Context, reg Registry, listen string) (lines []string, errs []error) {
	here, ok := serverFor(listen)
	if !ok {
		return nil, nil
	}
	for _, c := range reg {
		if ctx.Err() != nil {
			break
		}
		readsFiles := !c.Traits().StatusRunsCLI
		if !readsFiles {
			det, err := c.Detect(ctx)
			if err != nil {
				errs = append(errs, fmt.Errorf("%s: %w", c.ID(), err))
				continue
			}
			if !det.Found || det.Outdated != "" {
				// An agent too old to show its integration's options is not
				// asked them: where it reports cannot be known, and a line on
				// every start that might be wrong would be noise.
				continue
			}
		}
		st, err := c.Status(ctx)
		if err != nil {
			errs = append(errs, fmt.Errorf("%s: %w", c.ID(), err))
			continue
		}
		if !st.Installed || st.Gone {
			// Not connected, or nothing left that would report.
			continue
		}
		if !st.Enabled {
			if readsFiles {
				lines = append(lines, fmt.Sprintf("%s does not report to Flightdeck: %s", c.Name(), st.TurnOn))
			}
			continue
		}
		if readsFiles && st.Update != "" {
			lines = append(lines, fmt.Sprintf("Flightdeck's integration for %s is out of date (%s). To update it, run: flightdeck connect %s",
				c.Name(), st.Update, c.ID()))
		}
		if _, local := parseLocal(st.Server); !local || reportsHere(st.Server, listen) {
			continue
		}
		saved := printable(st.Server)
		if strings.TrimSpace(saved) == "" {
			saved = DefaultServer
		}
		lines = append(lines, fmt.Sprintf("%s reports to %s, not to this server at %s: its sessions are not recorded here. To report here, run: %s",
			c.Name(), saved, here, connectCommand(c.ID(), here)))
	}
	return lines, errs
}

// unansweredNote is the listing's line for an agent whose integration
// reports to st.Server: "" unless that is an http:// server on this
// machine where no Flightdeck answers. Then it names the instance
// running here and the command that points the agent at it, or, with
// none running, says how to start one there.
func unansweredNote(ctx context.Context, c Connector, st Status, dataDir string, answers AnswersFunc) string {
	if _, local := parseLocal(st.Server); !local || answers(ctx, st.Server) {
		return ""
	}
	if inst, found := findRunning(ctx, dataDir, answers); found {
		if reportsHere(st.Server, inst.Listen) {
			// It answered the moment before: nothing to point it at.
			return ""
		}
		return fmt.Sprintf("no Flightdeck answers there; the one running on this machine is at %s: %s",
			inst.Server, connectCommand(c.ID(), inst.Server))
	}
	// The listing's lines are phrases: lower-case, no full stop.
	note := strings.TrimSuffix(idleNote(st.Server), ".")
	return strings.ToLower(note[:1]) + note[1:]
}
