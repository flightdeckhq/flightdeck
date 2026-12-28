// Package cli parses the flightdeck binary's command line: a flag wins
// over its environment variable, which wins over the default.
package cli

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"strconv"
	"strings"

	"github.com/flightdeckhq/flightdeck/internal/datadir"
	"github.com/flightdeckhq/flightdeck/storage"
)

// DefaultListen is the listener's default address. It is a loopback
// address on purpose: the first run of the binary is a try-it on one
// machine, where the development token is the right default, and a
// deployment that serves other machines says so with --public, --listen
// or --domain and gets a minted token.
const DefaultListen = LoopbackHost + ":" + DefaultPort

// DefaultPort is the listener's port when --port, FLIGHTDECK_PORT and
// --listen leave it unsaid.
const DefaultPort = "4000"

// LoopbackHost is the address --port serves on, and the host a --listen
// port with no host gets: this machine only. IPv4, not ::1, because a
// container or a host may have no IPv6 on its loopback.
const LoopbackHost = "127.0.0.1"

// PublicHost is the address --public serves on: every interface. It is
// the address `--listen 0.0.0.0:<port>` names, and Go opens a listener
// on it as one socket that takes IPv6 connections too where the system
// allows it, so it reaches what [::] reaches.
const PublicHost = "0.0.0.0"

// The port range --port accepts. Port 0, which asks the system for any
// free port, is not among them: the start-up block, the sensor's
// FLIGHTDECK_SERVER and `flightdeck health` all need the port before
// the system would pick it.
const (
	minPort = 1
	maxPort = 65535
)

// Options is the parsed command line.
type Options struct {
	// Listen is the address of the one HTTP listener, resolved from
	// --listen, --port and --public (and their variables), always with a
	// host: a --listen port with no host is LoopbackHost's.
	Listen string
	// DatabaseURL names the database: postgres://… (or postgresql://…)
	// or sqlite://<path>. Empty means the SQLite file in the data dir,
	// which the caller resolves once the data dir is known.
	DatabaseURL string
	// DatabaseURLFile is the file DatabaseURL was read from
	// (--database-url-file, FLIGHTDECK_DATABASE_URL_FILE), as it was
	// given; empty when the URL came from --database-url or its
	// variable, or when there is none.
	DatabaseURLFile string
	// DataDir holds the SQLite database, the NATS store, the secrets
	// file and the TLS cache.
	DataDir string
	// NatsURL, when set, names an external NATS server; empty runs the
	// embedded one.
	NatsURL string
	// Domain, when set, serves TLS for that host with ACME certificates.
	Domain string
	// AllowedHosts are the extra host names the instance answers for
	// (--allowed-hosts), lower-case; see router.HostPolicy. Empty means
	// the default of the listen mode.
	AllowedHosts []string
	// Metrics starts the three services' metrics listeners.
	Metrics bool
	// OTLPContent is whether content from OpenTelemetry sources may be
	// stored (--otlp-content): OTLPContentDeclared or OTLPContentOff.
	// Empty for the version and the health command.
	OTLPContent string
	// Version prints the version and exits.
	Version bool
	// Health is the `flightdeck health` command: ask the instance that
	// runs with these settings whether it serves, and exit. Only Listen
	// and Domain matter to it.
	Health bool
	// HostlessListen is set when the listen address was a port with no
	// host (":4141"), which Listen holds with LoopbackHost: the address
	// as it was given, "--listen :4141" or "FLIGHTDECK_LISTEN=:4141", for
	// the binary's warning and refusal. Empty for any other address.
	HostlessListen string
	// Args are a Command's arguments that are not flags, in order.
	Args []string
}

// The variables of the three flags that choose the listen address.
const (
	listenEnv = "FLIGHTDECK_LISTEN"
	portEnv   = "FLIGHTDECK_PORT"
	publicEnv = "FLIGHTDECK_PUBLIC"
)

// OTLPContentEnv is the variable of --otlp-content, which ingestion and
// the workers read too: the binary hands them the resolved value in it.
const OTLPContentEnv = "FLIGHTDECK_OTLP_CONTENT"

// The values of --otlp-content, as the two services spell them.
const (
	// OTLPContentDeclared, the default, stores content when the exporter
	// declares that it may be.
	OTLPContentDeclared = "declared"
	// OTLPContentOff stores none, whatever an exporter declares.
	OTLPContentOff = "off"
)

// serviceLinkSchemes begin the value Kubernetes gives FLIGHTDECK_PORT
// in every pod of a namespace that has a Service named flightdeck: its
// service links (enableServiceLinks, on by default) set <SERVICE>_PORT
// to the Service's address, tcp://10.96.0.5:4000, in the protocol the
// Service's first port uses.
var serviceLinkSchemes = []string{"tcp://", "udp://", "sctp://"}

// HealthCommand is a subcommand, given as the first argument:
// `flightdeck health`. It takes the server's flags and reads the
// server's environment, so it finds the instance with no arguments
// wherever the instance itself was configured through the environment.
const HealthCommand = "health"

// ConnectCommand is the other subcommand, `flightdeck connect`: it
// connects coding agents to a Flightdeck server and has flags of its
// own (internal/connect), so the binary hands it the rest of the line
// before Parse sees it.
const ConnectCommand = "connect"

// ServiceCommand is `flightdeck service`: it runs the binary as a
// per-user background service (internal/service). It has subcommands of
// its own, so the binary hands it the rest of the line before Parse sees
// it; its install takes the server's flags through ParseCommand.
const ServiceCommand = "service"

// BackupCommand and RestoreCommand are `flightdeck backup [<file>]` and
// `flightdeck restore <file>` (internal/backup), which take the server's
// flags through ParseCommand and read the data dir and the database.
const (
	BackupCommand  = "backup"
	RestoreCommand = "restore"
)

// The two variables of the database setting: the URL itself, or a file
// that holds it.
const (
	databaseURLEnv     = "FLIGHTDECK_DATABASE_URL"
	databaseURLFileEnv = "FLIGHTDECK_DATABASE_URL_FILE"
)

// maxDatabaseURLFileBytes bounds how much of a --database-url-file is
// read. A URL is a few hundred bytes; four kibibytes leaves room for a
// long password and many options, and keeps a path that names some
// other, large file from being read into memory.
const maxDatabaseURLFileBytes = 4 << 10

// byteOrderMark is the UTF-8 encoding of U+FEFF, which some editors put
// at the start of a text file.
const byteOrderMark = string(rune(0xFEFF))

// ErrHelp is returned when the command line asked for the usage text,
// which Parse has written to the output.
var ErrHelp = flag.ErrHelp

// Command is a subcommand that takes the server's flags beside flags of
// its own, `flightdeck service install`: ParseCommand registers both on
// one flag set and resolves the server's as Parse does.
type Command struct {
	// Name is the command in messages: "flightdeck service install".
	Name string
	// Flags registers the command's own flags.
	Flags func(*flag.FlagSet)
	// Usage writes the command's usage text; the flags follow it.
	Usage func(io.Writer)
	// MaxArgs is how many arguments that are not flags the command takes
	// (`flightdeck restore <file>`), in Options.Args; flags may come
	// before and after them. More is a usage error.
	MaxArgs int
}

// Parse reads args (without the program name) against env, which maps
// a variable name to its value ("" when unset, as os.Getenv does), and
// writes usage to out on -h or an error.
func Parse(args []string, env func(string) string, out io.Writer) (Options, error) {
	return parse(args, env, out, nil)
}

// ParseCommand reads the command line of cmd: the server's flags and
// variables under Parse's rules, with cmd's own flags on the same set.
func ParseCommand(args []string, env func(string) string, out io.Writer, cmd Command) (Options, error) {
	return parse(args, env, out, &cmd)
}

func parse(args []string, env func(string) string, out io.Writer, cmd *Command) (Options, error) {
	name := "flightdeck"
	if cmd != nil {
		name = cmd.Name
	}
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.SetOutput(out)
	env = withoutServiceLinks(env)

	var o Options
	if cmd == nil && len(args) > 0 && args[0] == HealthCommand {
		o.Health = true
		args = args[1:]
	}
	// The listen address has three flags: --port and --public, which
	// combine, and --listen, which names the whole address. The value
	// is resolved after parsing (resolveListen).
	var port string
	portUsage := "port to serve the dashboard, /api and /ingest on, " + strconv.Itoa(minPort) + " to " + strconv.Itoa(maxPort) +
		": on " + LoopbackHost + ", this machine only, with the development token, unless --public is given (env " + portEnv + ")"
	fs.StringVar(&port, "port", envOr(env, portEnv, DefaultPort), portUsage)
	fs.StringVar(&port, "p", envOr(env, portEnv, DefaultPort), "short for --port")
	// A bad FLIGHTDECK_PUBLIC is reported after parsing, and only when
	// --public does not override it: --public=false, --version and
	// --help work whatever the variable holds.
	publicDefault, publicErr := envBool(env, publicEnv)
	var public bool
	fs.BoolVar(&public, "public", publicDefault,
		"serve every network interface ("+PublicHost+"), so other machines reach this server: it then refuses the development token "+
			"and uses an access token, created on its first start. Whoever can reach the server can read that token, so open it "+
			"only on a network you trust, or put it behind a proxy that authenticates (env "+publicEnv+")")
	fs.StringVar(&o.Listen, "listen", env(listenEnv),
		"one address to serve on, host:port, for example 10.0.0.5:4000; 0.0.0.0:4000 is every interface, a loopback host "+
			"enables the development token, and a port with no host (:4000) is "+LoopbackHost+". It names the whole address, so it "+
			"is not combined with --port or --public (env "+listenEnv+")")
	// The two URL flags are registered with no default and take their
	// environment value after parsing: the usage text prints every
	// flag's default, and these URLs hold a password or a token.
	fs.StringVar(&o.DatabaseURL, "database-url", "",
		"database to use instead of the SQLite file in the data dir: a Postgres URL, postgres://user:password@host:5432/db?sslmode=disable, "+
			"or another SQLite file, sqlite:///path/to/flightdeck.db (default: $FLIGHTDECK_DATABASE_URL, else the SQLite file in the data dir)")
	var databaseURLFile string
	fs.StringVar(&databaseURLFile, "database-url-file", "",
		"a file that holds the --database-url value, read at every start, so a password is on no command line; "+
			"not combined with --database-url (default: $"+databaseURLFileEnv+")")
	fs.StringVar(&o.DataDir, "data-dir", envOr(env, "FLIGHTDECK_DATA_DIR", datadir.Default()),
		"directory for the database ("+datadir.DatabaseFile+"), the message-bus store, the secrets file and the TLS cache (env FLIGHTDECK_DATA_DIR)")
	fs.StringVar(&o.NatsURL, "nats-url", "",
		"external NATS server URL (default: $FLIGHTDECK_NATS_URL, else an embedded server with no port)")
	fs.StringVar(&o.Domain, "domain", env("FLIGHTDECK_DOMAIN"),
		"public host name: serve HTTPS on :443 with a Let's Encrypt certificate and redirect :80 (env FLIGHTDECK_DOMAIN)")
	allowedHosts := fs.String("allowed-hosts", env("FLIGHTDECK_ALLOWED_HOSTS"),
		"comma-separated host names this server answers for besides localhost, IP addresses and --domain, for example "+
			"fd.internal,.example.com (a leading dot admits every name under it); \"*\" answers any name. Unset, a loopback "+
			"listen and --domain answer only for those, and a listen address beyond loopback answers any name (env FLIGHTDECK_ALLOWED_HOSTS)")
	metricsDefault, err := envBool(env, "FLIGHTDECK_METRICS")
	if err != nil {
		return Options{}, err
	}
	fs.BoolVar(&o.Metrics, "metrics", metricsDefault,
		"start the services' metrics listeners on ports 9102 (workers), 9103 (ingestion) and 9104 (query API) (env FLIGHTDECK_METRICS)")
	otlpContent := fs.String("otlp-content", envOr(env, OTLPContentEnv, OTLPContentDeclared),
		"whether content (prompts, responses, tool input and output) from OpenTelemetry sources may be stored: "+OTLPContentDeclared+
			", when the exporter declares flightdeck.capture_prompts=true, or "+OTLPContentOff+", never (env "+OTLPContentEnv+")")
	if cmd == nil {
		fs.BoolVar(&o.Version, "version", false, "print the version and exit")
		fs.Usage = func() {
			_, _ = fmt.Fprintf(out, "Usage: flightdeck [flags]\n       flightdeck %s [flags]\n       flightdeck %s [<agent>] [flags]\n"+
				"       flightdeck %s install|status|restart|remove\n"+
				"       flightdeck "+BackupCommand+" [<file>] [flags]\n       flightdeck "+RestoreCommand+" <file> [flags]\n\n"+
				"Runs the Flightdeck control plane: ingestion, workers, query API and the dashboard in one process.\n"+
				"With no flags it serves on %s, this machine only, and keeps its data in a SQLite database\n"+
				"under the data dir. --port 4100 serves on another port of this machine; --public lets other machines in\n"+
				"(every network interface, on the --port given); --listen <address>:<port> serves on one address.\n\n"+
				"flightdeck %s asks the instance that runs with the same --port, --public, --listen and --domain (or\n"+
				"their environment variables) whether it serves, prints one line and exits 0 when it does and 1 when it\n"+
				"does not: a container health check that needs no shell and no token.\n\n"+
				"flightdeck %s connects a coding agent on this machine to Flightdeck (flightdeck %s claude-code);\n"+
				"with no agent it lists the agents and whether each is connected. flightdeck %s --help has its flags.\n\n"+
				"flightdeck %s install keeps Flightdeck running in the background on Linux and macOS: it starts it now\n"+
				"and at every login, and again if it dies, with the flags given to install. flightdeck %s --help has the rest.\n\n"+
				"flightdeck "+BackupCommand+" copies the SQLite database, while Flightdeck runs or not, to <file> or under the data dir's\n"+
				"backups/; flightdeck "+RestoreCommand+" <file> puts a copy back, with Flightdeck stopped, keeping the database it replaces.\n"+
				"Both read --data-dir and the database flags; --help on either has the details.\n\nFlags:\n",
				HealthCommand, ConnectCommand, ServiceCommand, DefaultListen, HealthCommand, ConnectCommand, ConnectCommand, ConnectCommand,
				ServiceCommand, ServiceCommand)
			fs.PrintDefaults()
		}
	} else {
		cmd.Flags(fs)
		fs.Usage = func() {
			cmd.Usage(out)
			fs.PrintDefaults()
		}
	}

	usage := fs.Usage
	if o.Health {
		// A health check's output is a container's health log: a
		// mistyped flag is one line (the caller prints the error), not
		// the whole usage. -h still prints it.
		fs.SetOutput(io.Discard)
		fs.Usage = func() {}
	}
	maxArgs := 0
	if cmd != nil {
		maxArgs = cmd.MaxArgs
	}
	// The flag package stops at the first argument that is not a flag;
	// a command's arguments may come before its flags too, so parsing
	// resumes after each one.
	for rest := args; ; {
		if err := fs.Parse(rest); err != nil {
			if o.Health && errors.Is(err, flag.ErrHelp) {
				fs.SetOutput(out)
				usage()
			}
			return Options{}, err
		}
		if fs.NArg() == 0 {
			break
		}
		if len(o.Args) == maxArgs {
			fs.Usage()
			return Options{}, fmt.Errorf("unexpected argument %q", fs.Arg(0))
		}
		o.Args = append(o.Args, fs.Arg(0))
		rest = fs.Args()[1:]
	}
	// A flag given on the command line wins, an empty one included.
	given := map[string]bool{}
	fs.Visit(func(f *flag.Flag) { given[f.Name] = true })
	if !given["nats-url"] {
		o.NatsURL = env("FLIGHTDECK_NATS_URL")
	}
	if o.Version {
		return o, nil
	}
	if publicErr != nil && !given["public"] {
		return Options{}, publicErr
	}
	if o.Listen, o.HostlessListen, err = resolveListen(given, o.Listen, port, public, env); err != nil {
		return Options{}, err
	}
	if o.AllowedHosts, err = parseAllowedHosts(*allowedHosts); err != nil {
		return Options{}, err
	}
	if o.Health {
		// The health command opens no database: a URL it would refuse
		// is the server's to report.
		return o, nil
	}
	if err := CheckOTLPContent(*otlpContent); err != nil {
		return Options{}, err
	}
	o.OTLPContent = *otlpContent
	if o.DatabaseURL, o.DatabaseURLFile, err = resolveDatabaseURL(given, o.DatabaseURL, databaseURLFile, env); err != nil {
		return Options{}, err
	}
	return o, nil
}

// resolveDatabaseURL decides the database URL from --database-url and
// --database-url-file and their variables, given holding the flags on the
// command line and url and file the two flags' values. The two are one
// setting, so the rule is --listen's: a flag beats its variable, a flag
// of either form overrides the other form's variable, and the two forms
// given together, as flags or, with no flag deciding, as variables, are
// a usage error that names both. The second result is the file the URL
// was read from, as given. A message never carries the URL, only its
// scheme, nor the file's content.
func resolveDatabaseURL(given map[string]bool, url, file string, env func(string) string) (string, string, error) {
	switch {
	case given["database-url"] && given["database-url-file"]:
		return "", "", errors.New("--database-url and --database-url-file were both given; they are two ways to name one database, " +
			"so give one of them: --database-url-file keeps a password off the command line")
	case given["database-url"]:
	case given["database-url-file"]:
	case env(databaseURLEnv) != "" && env(databaseURLFileEnv) != "":
		return "", "", fmt.Errorf("%s and %s are both set; they are two ways to name one database, so set one of them. "+
			"An empty value counts as unset, and a flag on the command line overrides both", databaseURLEnv, databaseURLFileEnv)
	case env(databaseURLFileEnv) != "":
		file = env(databaseURLFileEnv)
	default:
		url = env(databaseURLEnv)
	}
	source := "--database-url (" + databaseURLEnv + ")"
	if given["database-url-file"] || (!given["database-url"] && file != "") {
		if strings.TrimSpace(file) == "" {
			return "", "", errors.New("--database-url-file is empty; give the file that holds the database URL, or leave it out " +
				"to keep the data in " + datadir.DatabaseFile + " under the data dir")
		}
		read, err := ReadDatabaseURLFile(file)
		if err != nil {
			return "", "", err
		}
		url, source = read, "the file "+file+" (--database-url-file)"
	} else {
		file = ""
	}
	url = strings.TrimSpace(url)
	if err := checkDatabaseURL(url, source); err != nil {
		return "", "", err
	}
	return url, file, nil
}

// ReadDatabaseURLFile returns the URL a --database-url-file holds: its
// content without surrounding white space or a byte-order mark. The
// messages name the file, never its content.
func ReadDatabaseURLFile(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		// The os error names the path.
		return "", fmt.Errorf("--database-url-file (%s): %w", databaseURLFileEnv, err)
	}
	defer func() { _ = f.Close() }()
	data, err := io.ReadAll(io.LimitReader(f, maxDatabaseURLFileBytes+1))
	if err != nil {
		return "", fmt.Errorf("--database-url-file (%s): read %s: %w", databaseURLFileEnv, path, err)
	}
	if len(data) > maxDatabaseURLFileBytes {
		return "", fmt.Errorf("--database-url-file (%s): %s is larger than a database URL (%d bytes at most)",
			databaseURLFileEnv, path, maxDatabaseURLFileBytes)
	}
	url := strings.TrimSpace(strings.TrimPrefix(string(data), byteOrderMark))
	if url == "" {
		return "", fmt.Errorf("--database-url-file (%s): %s is empty; put the database URL in it, for example "+
			"postgres://user:password@host:5432/db?sslmode=disable", databaseURLFileEnv, path)
	}
	return url, nil
}

// resolveListen decides the listen address from --listen on one side
// and --port and --public on the other, given holding the flags that
// are on the command line and listen, port and public their values
// (a flag's variable when it is not given). --listen names the whole
// address, so it combines with neither of the others. A flag beats its
// variable, and a flag of either side overrides the other side's
// variables; the two sides given together, as flags or, with no flag
// deciding, as variables, are a usage error that names both. The second
// result is the listen address as it was given when it had no host
// (Options.HostlessListen).
func resolveListen(given map[string]bool, listen, port string, public bool, env func(string) string) (addr, hostless string, err error) {
	portFlag := ""
	switch {
	case given["port"]:
		portFlag = "--port"
	case given["p"]:
		portFlag = "-p"
	}
	switch {
	case given["listen"] && portFlag != "":
		return "", "", bothFlags(portFlag)
	case given["listen"] && given["public"]:
		return "", "", bothFlags("--public")
	case given["listen"]:
		return listenAddress(listen, "--listen ")
	case portFlag != "" || given["public"]:
		// FLIGHTDECK_LISTEN is overridden by a flag of the other side.
	case env(listenEnv) != "":
		switch {
		case env(portEnv) != "":
			return "", "", bothVariables(portEnv)
		case env(publicEnv) != "":
			return "", "", bothVariables(publicEnv)
		}
		return listenAddress(listen, listenEnv+"=")
	}
	addr, err = portAddress(port, public)
	return addr, "", err
}

// listenAddress checks a --listen value and gives a port with no host
// (":4100", "[]:4100") the loopback host: an address that serves other
// machines is written out (0.0.0.0:4100, [::]:4100, one interface's
// address) or spelled --public. A host-less value comes back as given,
// prefixed with how it was given (source), as the second result. A
// number alone and an IPv6 address without brackets are refused with
// the form to write; any other value the bind reports, as it always has.
func listenAddress(raw, source string) (addr, hostless string, err error) {
	addr = strings.TrimSpace(raw)
	if addr == "" {
		return "", "", errors.New("--listen (" + listenEnv + ") must not be empty: give host:port, for example 10.0.0.5:4000, " +
			"or leave it out to serve on " + DefaultListen)
	}
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		switch {
		case decimal(addr):
			return "", "", fmt.Errorf("--listen (%s) got %s, a port with no address; for that port on this machine give --port %s "+
				"(%s=%s), and for another address --listen <address>:%s", listenEnv, addr, addr, portEnv, addr, addr)
		case strings.Count(addr, ":") > 1 && !strings.ContainsAny(addr, "[]"):
			return "", "", unbracketed(addr)
		}
		return addr, "", nil
	}
	if host == "" {
		return net.JoinHostPort(LoopbackHost, port), source + addr, nil
	}
	return addr, "", nil
}

// unbracketed is the refusal of an IPv6 address written without the
// brackets that set it off from its port: in ::1:4000 no colon says
// where the address ends, and ::1 alone has no port. The hint brackets
// the address the value most likely means.
func unbracketed(addr string) error {
	hint := "[" + addr + "]:<port>"
	if i := strings.LastIndex(addr, ":"); i > 0 && decimal(addr[i+1:]) {
		if _, err := netip.ParseAddr(addr[:i]); err == nil {
			hint = "[" + addr[:i] + "]:" + addr[i+1:]
		}
	}
	return fmt.Errorf("--listen (%s) got %s, an IPv6 address without brackets; an IPv6 address goes in brackets "+
		"before its port, for example %s", listenEnv, addr, hint)
}

// withoutServiceLinks is env with a Kubernetes service link's value of
// FLIGHTDECK_PORT (serviceLinkSchemes) read as unset, for the port and
// for the conflict with FLIGHTDECK_LISTEN alike: nobody set it, and it
// is no port.
func withoutServiceLinks(env func(string) string) func(string) string {
	return func(key string) string {
		v := env(key)
		if key == portEnv && serviceLink(v) {
			return ""
		}
		return v
	}
}

func serviceLink(v string) bool {
	v = strings.ToLower(strings.TrimSpace(v))
	for _, scheme := range serviceLinkSchemes {
		if strings.HasPrefix(v, scheme) {
			return true
		}
	}
	return false
}

// portAddress is the address of --port and --public: the port on the
// loopback host, or on every interface with --public.
func portAddress(raw string, public bool) (string, error) {
	v := strings.TrimSpace(raw)
	n, err := strconv.Atoi(v)
	if err != nil || !decimal(v) || n < minPort || n > maxPort {
		return "", fmt.Errorf("--port (%s) got %q; it takes a port number from %d to %d, for example --port 4100",
			portEnv, raw, minPort, maxPort)
	}
	host := LoopbackHost
	if public {
		host = PublicHost
	}
	return net.JoinHostPort(host, strconv.Itoa(n)), nil
}

// decimal reports whether s is one or more ASCII digits and nothing else.
func decimal(s string) bool {
	return s != "" && strings.Trim(s, "0123456789") == ""
}

// listenForms is the end of both conflict messages: the three ways to
// say where to listen, in the spelling of flags or of variables.
func listenForms(port, public, listen string) string {
	return port + "<port> for another port on this machine, " + public + " (with " + strings.TrimRight(port, "= ") +
		" for another port) to let other machines in, or " + listen + "<address>:<port> for one address"
}

func bothFlags(other string) error {
	return fmt.Errorf("--listen and %s were both given; --listen names the whole address, so give one of them: %s",
		other, listenForms("--port ", "--public", "--listen "))
}

func bothVariables(other string) error {
	return fmt.Errorf("%s and %s are both set; %s names the whole address, so set one of them: %s. "+
		"An empty value counts as unset, and a flag on the command line overrides both",
		listenEnv, other, listenEnv, listenForms(portEnv+"=", publicEnv+"=true", listenEnv+"="))
}

// checkDatabaseURL accepts an empty URL (the SQLite file in the data
// dir), a Postgres URL and a sqlite:// URL that names a file, and
// refuses anything else with the accepted forms, naming source, where
// the URL came from. The message carries the URL's scheme only: the
// rest may hold a password.
func checkDatabaseURL(raw, source string) error {
	if raw == "" {
		return nil
	}
	backend, err := storage.BackendOf(raw)
	if err != nil {
		scheme, _, found := strings.Cut(raw, "://")
		if !found || scheme == "" {
			scheme = "a value with no scheme"
		} else {
			scheme += "://"
		}
		return fmt.Errorf("%s got %s; it takes a Postgres URL "+
			"(postgres://user:password@host:5432/db or postgresql://…) or a SQLite file (sqlite:///path/to/flightdeck.db). "+
			"Leave it out to keep the data in %s under the data dir", source, scheme, datadir.DatabaseFile)
	}
	if backend == storage.SQLite {
		if path := storage.SQLitePath(raw); path == "" || strings.HasPrefix(path, ":memory:") {
			return errors.New(source + " names no SQLite file: " +
				"give a path after the scheme, for example sqlite:///var/lib/flightdeck/flightdeck.db")
		}
	}
	return nil
}

// CheckOTLPContent refuses a value of --otlp-content that is not one of
// the two, naming both: a typo in a setting that keeps content out must
// not fall back to the value that lets it in.
func CheckOTLPContent(v string) error {
	if v == OTLPContentDeclared || v == OTLPContentOff {
		return nil
	}
	return fmt.Errorf("--otlp-content (%s) got %q; it takes %s (content from OpenTelemetry sources is stored when the exporter "+
		"declares it) or %s (it is never stored)", OTLPContentEnv, v, OTLPContentDeclared, OTLPContentOff)
}

// parseAllowedHosts splits --allowed-hosts into its entries, lower-case.
// An entry is a host name, a host name with a leading dot (that name
// and every name under it) or "*" (any name). A port, a scheme or a
// path is refused: the check is on the name alone, and an entry that
// silently never matched would lock its operator out.
func parseAllowedHosts(raw string) ([]string, error) {
	var hosts []string
	for _, entry := range strings.Split(raw, ",") {
		entry = strings.ToLower(strings.TrimSpace(entry))
		if entry == "" {
			continue
		}
		name := strings.TrimPrefix(entry, ".")
		if entry != "*" && (name == "" || strings.Trim(name, "abcdefghijklmnopqrstuvwxyz0123456789-.") != "" ||
			strings.HasPrefix(name, ".") || strings.HasSuffix(name, ".") || strings.Contains(name, "..")) {
			return nil, fmt.Errorf("--allowed-hosts (FLIGHTDECK_ALLOWED_HOSTS) entry %q is not a host name: "+
				"give names without a scheme, a port or a path, separated by commas, for example fd.internal,.example.com", entry)
		}
		hosts = append(hosts, entry)
	}
	return hosts, nil
}

func envOr(env func(string) string, key, def string) string {
	if v := env(key); v != "" {
		return v
	}
	return def
}

func envBool(env func(string) string, key string) (bool, error) {
	v := env(key)
	if v == "" {
		return false, nil
	}
	b, err := strconv.ParseBool(v)
	if err != nil {
		return false, fmt.Errorf("%s must be true or false, got %q", key, v)
	}
	return b, nil
}
