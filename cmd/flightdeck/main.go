// Command flightdeck runs the Flightdeck control plane as one process:
// the ingestion API, the workers and the query API as goroutines, an
// embedded NATS server as the bus, and the dashboard served from the
// binary, behind one listener. The database is a SQLite file in the
// data dir, or the Postgres database --database-url names.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"strconv"
	"sync"
	"syscall"
	"time"

	apiapp "github.com/flightdeckhq/flightdeck/api/app"
	ingestionapp "github.com/flightdeckhq/flightdeck/ingestion/app"
	"github.com/flightdeckhq/flightdeck/internal/agenthook"
	"github.com/flightdeckhq/flightdeck/internal/backup"
	"github.com/flightdeckhq/flightdeck/internal/bootstrap"
	"github.com/flightdeckhq/flightdeck/internal/cli"
	"github.com/flightdeckhq/flightdeck/internal/connect"
	"github.com/flightdeckhq/flightdeck/internal/datadir"
	"github.com/flightdeckhq/flightdeck/internal/health"
	"github.com/flightdeckhq/flightdeck/internal/natsembed"
	"github.com/flightdeckhq/flightdeck/internal/router"
	"github.com/flightdeckhq/flightdeck/internal/serve"
	// The background service of `flightdeck service`; this file's own
	// `service` type is one of the three in-process services.
	background "github.com/flightdeckhq/flightdeck/internal/service"
	// The process's local time zone is UTC from the moment it starts.
	_ "github.com/flightdeckhq/flightdeck/internal/utc"
	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/webui"
	workersapp "github.com/flightdeckhq/flightdeck/workers/app"
	"github.com/nats-io/nats.go"
	"golang.org/x/term"
)

// version is set at build time from the VERSION file (make build-flightdeck).
var version = "dev"

// shutdownTimeout bounds each step of the exit: the HTTP drain, then the
// services' stop. The services have their own SHUTDOWN_TIMEOUT_SECS
// (30 s by default) inside the second step.
const shutdownTimeout = 30 * time.Second

// lockSuffix names the lock file of a SQLite database: the database's
// path with this suffix, beside the file it guards. `flightdeck restore`
// takes the same lock, so the two never run on one file at once.
const lockSuffix = datadir.DatabaseLockSuffix

// The Postgres connections of one flightdeck process. Each service has
// a pool of its own (storage.DB.Share), which alone would be
// max(4, NumCPU) connections: three of them on a 32-core host, with the
// root pool, come to 128 against the 100 a Postgres server accepts by
// default, three of which it keeps for superusers. So the process has a
// budget and divides it.
const (
	// postgresConnBudget is the most connections the process opens.
	// Eighty leaves seventeen of the default's ninety-seven for
	// everything else that talks to the server: a psql session, a
	// backup, monitoring, a migration.
	postgresConnBudget = 80
	// postgresRootPoolConns caps the pool the binary opens first. After
	// the start-up check of the dashboard token nothing uses it; two
	// connections cover that check.
	postgresRootPoolConns = 2
	// postgresListenConns is the number of dedicated LISTEN connections
	// the storage bus holds: the WebSocket hub's fleet subscription and
	// the token-revocation subscriptions of the query API and of
	// ingestion.
	postgresListenConns = 3
	// postgresServices is the number of service pools: ingestion, the
	// workers, the query API.
	postgresServices = 3
)

// postgresServicePoolConns is the size of each service's Postgres pool
// on a host with numCPU processors: a connection per processor, as the
// storage module sizes a pool, no fewer than that module's floor and
// no more than a third of what the budget leaves after the root pool
// and the LISTEN connections (25).
func postgresServicePoolConns(numCPU int) int {
	share := (postgresConnBudget - postgresRootPoolConns - postgresListenConns) / postgresServices
	return min(max(storage.PostgresMinOpenConns, numCPU), share)
}

// databaseConnectBudget is how long the binary keeps trying to reach a
// database that does not answer yet: a Postgres that starts beside it
// (compose brings both up at once; a Kubernetes rollout restarts them
// independently) refuses connections for its first seconds. Sixty
// seconds is the budget the three services use when they run alone; it
// outlasts the compose Postgres healthcheck's worst case and still
// fails a wrong host within the first minute. It is spent only on a
// database that may yet come up: a refused password, a database that
// does not exist, a URL that does not parse or a SQLite file that
// cannot be opened ends the start at once.
const databaseConnectBudget = 60 * time.Second

// newBus makes the storage bus the three services share. A binary test
// replaces it to keep the query API from subscribing.
var newBus = storage.NewBus

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

// hookAgents are the coding agents whose hooks `flightdeck agent-hook` can
// handle. No agent has a handler yet; the tests add one of their own.
var hookAgents []agenthook.Agent

func run(args []string, stdout, stderr *os.File) int {
	if len(args) > 0 && args[0] == agenthook.Subcommand {
		// First and apart: a coding agent runs it before every tool call and
		// reads any other exit status as a refusal.
		agenthook.Main(args[1:], agenthook.IO{
			Agents:  hookAgents,
			Version: version,
			Getenv:  os.Getenv,
			Stdin:   os.Stdin,
			Stdout:  stdout,
			Exit:    os.Exit,
		})
		return 0
	}
	if len(args) > 0 && args[0] == cli.ConnectCommand {
		// Ctrl+C or SIGTERM cancels the command, which ends the agent CLI
		// it runs: that CLI is in a process group of its own, which the
		// terminal's Ctrl+C does not reach.
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		return connect.Main(ctx, args[1:], connect.IO{
			Registry: connect.Default(),
			Version:  version,
			Getenv:   os.Getenv,
			Stdin:    os.Stdin,
			Stdout:   stdout,
			Stderr:   stderr,
			// The command asks before it changes anything only when a
			// person can answer: stdin and stdout both a terminal.
			Interactive: term.IsTerminal(int(os.Stdin.Fd())) && term.IsTerminal(int(stdout.Fd())),
		})
	}
	if len(args) > 0 && args[0] == cli.ServiceCommand {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		rt := background.System(stdout, stderr)
		// Once the service answers, where the coding agents on this
		// machine report, as a loopback start asks: the service's own
		// warning goes to its log, which nobody reads at install.
		rt.AgentNotes = func(ctx context.Context, listen string) []string {
			lines, _ := connect.CheckReporting(ctx, agentRegistry(agentEnvironment(os.Environ())), listen)
			return lines
		}
		return background.Main(ctx, args[1:], rt)
	}
	if len(args) > 0 && (args[0] == cli.BackupCommand || args[0] == cli.RestoreCommand) {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		return backup.Main(ctx, args[0], args[1:], backup.IO{
			Stdout: stdout,
			Stderr: stderr,
			Getenv: os.Getenv,
			Now:    time.Now,
			// A restore refused by the data dir's lock names the service
			// when the service is what holds it.
			ServiceHint: func(ctx context.Context, pid int) string {
				ctx, cancel := context.WithTimeout(ctx, serviceProbeTimeout)
				defer cancel()
				if _, servicePID, ok := serviceRunning(ctx); !ok || servicePID != pid {
					return ""
				}
				return "Stop it with flightdeck service remove (flightdeck service status shows its flags first), " +
					"restore, then start it again with flightdeck service install and those flags"
			},
		})
	}
	opts, err := cli.Parse(args, os.Getenv, stderr)
	if errors.Is(err, cli.ErrHelp) {
		return 0
	}
	if err != nil {
		_, _ = fmt.Fprintln(stderr, "flightdeck:", err)
		if len(args) > 0 && args[0] == cli.HealthCommand {
			// A health check has two answers. Docker reserves exit
			// status 2 of a HEALTHCHECK command, so a mistyped flag is
			// "not healthy" too.
			return 1
		}
		return 2
	}
	if opts.Version {
		_, _ = fmt.Fprintln(stdout, "flightdeck", version)
		return 0
	}
	if opts.Health {
		return runHealth(opts, stdout, stderr)
	}
	if err := hostlessWithSuppliedToken(opts, os.Getenv); err != nil {
		_, _ = fmt.Fprintln(stderr, "flightdeck:", err)
		return 2
	}
	if err := serveAll(opts, stdout); err != nil {
		if errors.As(err, new(*serviceConflictError)) {
			_, _ = fmt.Fprintln(stderr, "flightdeck:", serviceRunningLine)
		}
		_, _ = fmt.Fprintln(stderr, "flightdeck:", err)
		return 1
	}
	return 0
}

// serviceRunningLine is printed before the error of a start that found
// its port or its data dir taken by the service `flightdeck service
// install` runs: the plain "in use" would send the user looking for a
// process they did not start by hand.
const serviceRunningLine = "Flightdeck is already running as a service: flightdeck service status"

// serviceProbeTimeout bounds the question to the service manager on that
// failure: systemctl and launchctl answer in milliseconds, and the start
// has already failed, so the answer is worth two seconds at most.
const serviceProbeTimeout = 2 * time.Second

// serviceRunning reports the installed service's settings and its PID
// when it runs; the tests replace it.
var serviceRunning = func(ctx context.Context) (background.Config, int, bool) {
	return background.Running(ctx, background.System(io.Discard, io.Discard))
}

// serviceConflictError is a start refused by a port or a data dir that
// the running service holds.
type serviceConflictError struct{ err error }

func (e *serviceConflictError) Error() string { return e.err.Error() }
func (e *serviceConflictError) Unwrap() error { return e.err }

// asService marks err, a start refused by a busy port or a held lock, as
// the service's doing when the installed service runs on this start's
// port or its data dir. The process that is the service is not: its own
// refusal (another process took the port first) is not one it holds.
func asService(err error, opts cli.Options) error {
	if opts.Domain != "" {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), serviceProbeTimeout)
	defer cancel()
	c, pid, ok := serviceRunning(ctx)
	if !ok || pid == os.Getpid() || !sameInstance(c, opts) {
		return err
	}
	return &serviceConflictError{err: err}
}

// sameInstance reports whether a start with opts would take the port or
// the data dir of the service that runs c.
func sameInstance(c background.Config, opts cli.Options) bool {
	_, servicePort, err1 := net.SplitHostPort(c.Listen)
	_, port, err2 := net.SplitHostPort(opts.Listen)
	if err1 == nil && err2 == nil && servicePort == port {
		return true
	}
	return samePath(c.DataDir, opts.DataDir)
}

// samePath compares two paths once they are absolute and their links
// resolved.
func samePath(a, b string) bool {
	canon := func(p string) string {
		if abs, err := filepath.Abs(p); err == nil {
			p = abs
		}
		if real, err := filepath.EvalSymlinks(p); err == nil {
			p = real
		}
		return p
	}
	return a != "" && b != "" && canon(a) == canon(b)
}

// hostlessWithSuppliedToken refuses the one start that a listen port
// with no host (":4141") would silently turn into another mode. A
// supplied dashboard token says the instance runs beyond loopback (a
// reverse proxy on this machine forwarding to it, say), which is what
// ":4141" used to bind; it now binds this machine only, where the
// supplied token is ignored and the development token is used. So the
// operator writes the address out, either way. --domain binds its own
// ports, so a host-less listen address changes nothing there.
func hostlessWithSuppliedToken(opts cli.Options, getenv func(string) string) error {
	if opts.HostlessListen == "" || opts.Domain != "" {
		return nil
	}
	variable := bootstrap.TokenFileEnv
	if getenv(variable) == "" {
		if variable = bootstrap.TokenEnv; getenv(variable) == "" {
			return nil
		}
	}
	_, port, _ := net.SplitHostPort(opts.Listen)
	return fmt.Errorf("%s has no host, which means this machine only (%s), where the development token is used and the "+
		"supplied dashboard token (%s) would be ignored; write the address out: --listen 0.0.0.0:%s or --public --port %s to "+
		"serve other machines with the supplied token, or --listen %s or --port %s for this machine only (a reverse proxy on "+
		"this machine then serves the development token)", opts.HostlessListen, opts.Listen, variable, port, port, opts.Listen, port)
}

// warnHostless logs, once at start-up, that a listen port with no host
// now means this machine only, for the operator who wrote ":4141" to
// serve other machines.
func warnHostless(opts cli.Options) {
	if opts.HostlessListen == "" || opts.Domain != "" {
		return
	}
	_, port, _ := net.SplitHostPort(opts.Listen)
	slog.Warn(fmt.Sprintf("the listen address has no host, so the server listens on this machine only, where the development "+
		"token is used; write --listen 0.0.0.0:%s or --public --port %s to serve other machines, or --listen %s or --port %s "+
		"to keep this without the warning", port, port, opts.Listen, port), "given", opts.HostlessListen, "listen", opts.Listen)
}

// checkBound refuses a listener whose socket disagrees with the mode its
// address was read as. The development token and the Host check are
// decided from the address as written, before it is bound, and a name
// the system resolves at bind time can bind loopback while it reads as
// an address beyond (a hosts-file entry for 127.0.1.1, 127.1 through
// the C resolver) or the other way round. Either way the mode would be
// wrong for the socket: the development token served beyond this
// machine, or a loopback-only instance with the Host check off, which a
// DNS-rebinding page can read the token from.
func checkBound(dev bool, listen string, bound net.Addr) error {
	tcp, ok := bound.(*net.TCPAddr)
	if !ok {
		return nil
	}
	port := strconv.Itoa(tcp.Port)
	switch loopback := tcp.IP.IsLoopback(); {
	case dev && !loopback:
		return fmt.Errorf("--listen %s reads as this machine only but bound %s, which is not a loopback address, so the "+
			"development token would be served beyond this machine; write the address out: --port %s for this machine only, "+
			"or --listen <address>:%s (--public --port %s for every interface)", listen, bound, port, port, port)
	case !dev && loopback:
		return fmt.Errorf("--listen %s bound %s, a loopback address, but does not read as one, so the server would run "+
			"in the mode of an address beyond this machine with the Host check off; write --port %s or --listen 127.0.0.1:%s "+
			"for this machine only, or --public --port %s or --listen <this machine's address>:%s to serve other machines",
			listen, bound, port, port, port, port)
	}
	return nil
}

// runHealth is `flightdeck health`: it asks the instance that runs with
// opts' listen address and domain whether its two HTTP services answer,
// prints one line and returns 0 when they do and 1 when they do not.
// It touches nothing else: no data dir, no database, no token.
func runHealth(opts cli.Options, stdout, stderr *os.File) int {
	target, err := health.TargetFor(opts.Listen, opts.Domain)
	if err != nil {
		_, _ = fmt.Fprintln(stderr, "unhealthy:", err)
		return 1
	}
	ctx, cancel := context.WithTimeout(context.Background(), health.Timeout)
	defer cancel()
	answered, err := health.Check(ctx, target)
	if err != nil {
		_, _ = fmt.Fprintln(stderr, "unhealthy:", err)
		return 1
	}
	_, _ = fmt.Fprintf(stdout, "healthy: %s answers /api/health and /ingest/health\n", answered)
	return 0
}

// listeners are the bound sockets of one mode: plain on the listen
// address (--port, --public or --listen), or :443 and :80 with --domain.
type listeners struct {
	plain, https, redirect net.Listener
}

func (l *listeners) closeAll() {
	for _, ln := range []net.Listener{l.plain, l.https, l.redirect} {
		if ln != nil {
			_ = ln.Close()
		}
	}
}

// bind opens the sockets of the mode before anything else is touched: a
// busy port, or a privileged one the process may not bind, is the most
// common failure, and it should be reported before any side effect.
func bind(opts cli.Options) (*listeners, error) {
	var l listeners
	var err error
	if opts.Domain == "" {
		l.plain, err = serve.Listen(opts.Listen)
		return &l, err
	}
	if l.https, err = serve.Listen(serve.HTTPSPort); err != nil {
		return nil, err
	}
	if l.redirect, err = serve.Listen(serve.HTTPPort); err != nil {
		l.closeAll()
		return nil, err
	}
	return &l, nil
}

func serveAll(opts cli.Options, stdout *os.File) error {
	// Before the first line is written, and before the data dir's lock: a
	// service that fails and is started again for ever fills its log too.
	serviceLog := outputLog{stdout: stdout, stderr: os.Stderr, path: filepath.Join(opts.DataDir, datadir.ServiceLogFile)}
	serviceLog.capAndReport()
	dev := bootstrap.DevMode(opts.Listen, opts.Domain)
	// Read before setServiceEnv adds the services' variables: the check
	// of the agents runs their commands in this, without the server's own.
	agentEnv := agentEnvironment(os.Environ())
	warnHostless(opts)
	// Read before anything is bound or written: a token that is refused
	// stops the start with nothing done.
	supplied, err := bootstrap.LoadSupplied(os.Getenv)
	if err != nil {
		return err
	}
	if supplied != nil {
		switch {
		case dev:
			slog.Warn("the supplied dashboard token is ignored: the server listens on loopback only, where the development token is used",
				"variable", supplied.Source)
			supplied = nil
		case supplied.Shadowed:
			slog.Warn("both dashboard token variables are set; the file is used", "used", bootstrap.TokenFileEnv, "ignored", bootstrap.TokenEnv)
		}
	}

	lns, err := bind(opts)
	if err != nil {
		return asService(err, opts)
	}
	defer lns.closeAll()
	if lns.plain != nil {
		if err := checkBound(dev, opts.Listen, lns.plain.Addr()); err != nil {
			return err
		}
	}

	layout, err := datadir.Ensure(opts.DataDir)
	if err != nil {
		return err
	}
	if layout.Warning != "" {
		slog.Warn(layout.Warning)
	}
	if !datadir.LockSupported {
		slog.Warn("this platform has no file lock: a second flightdeck on this data dir or database will not be refused",
			"os", runtime.GOOS)
	}
	// One process per data dir: the bus store and the secrets file have
	// one owner. Taken before anything in the directory is written.
	dirLock, err := datadir.Acquire(layout.Lock)
	if err != nil {
		return asService(dataDirInUse(err, layout.Root), opts)
	}
	defer dirLock.Release()
	// The lock is held: whatever SQLite files an earlier process left in
	// the temporary directory belong to nobody. Without the directory
	// SQLite in this mode would have nowhere for its temporary files.
	tmpWarning, err := datadir.PrepareTmp(layout.Tmp)
	if err != nil {
		return err
	}
	if tmpWarning != "" {
		slog.Warn(tmpWarning)
	}
	// The instance file belongs to the lock's holder: one there now was
	// left by an instance that was killed. Removed in every mode, so a
	// start on --public leaves none to follow.
	if err := datadir.RemoveInstance(layout.Root); err != nil {
		slog.Warn("the data dir names an earlier instance that cannot be removed; flightdeck connect ignores it once it does not answer", "err", err)
	}
	secrets, err := datadir.LoadSecrets(layout.Secrets)
	if err != nil {
		return err
	}

	database, err := resolveDatabase(opts.DatabaseURL, layout)
	if err != nil {
		return err
	}
	if database.backend == storage.SQLite {
		// One process per SQLite file: the single writer connection and
		// the in-process bus are per process, so a second process on
		// the file would write past both.
		fileLock, err := datadir.Acquire(database.path + lockSuffix)
		if err != nil {
			return asService(databaseInUse(err, database.path), opts)
		}
		defer fileLock.Release()
		// A restore that stopped halfway (a crash, a power loss) is
		// finished or undone before the file is opened or created, so a
		// start never serves an empty database in place of either.
		if note, err := backup.RecoverInterrupted(context.Background(), database.path); err != nil {
			return err
		} else if note != "" {
			slog.Warn(note)
		}
		// Nor one that a restore moved aside and did not put back: an
		// empty database created in its place would be served instead.
		if err := backup.LostDatabase(database.path); err != nil {
			return err
		}
		if err := datadir.CreatePrivate(database.path); err != nil {
			return err
		}
		// SQLite's temporary files (a sort or an index build too large
		// for memory) go into the data dir, the one place the process
		// may always write: on a read-only root filesystem SQLite finds
		// no other directory and the statement fails. Set before the
		// database is opened or migrated.
		storage.SetSQLiteTempDir(layout.Tmp)
	}

	// The services read their configuration from the environment the
	// standalone binaries use, so every tuning variable keeps its name,
	// bounds and default; the binary sets the values its flags decide.
	if err := setServiceEnv(opts, database.url, dev, secrets); err != nil {
		return err
	}
	ingCfg, err := ingestionapp.LoadEnv()
	if err != nil {
		return err
	}
	ingCfg.ListenAddr = ""
	wrkCfg, err := workersapp.LoadEnv()
	if err != nil {
		return err
	}
	apiCfg, err := apiapp.LoadEnv()
	if err != nil {
		return err
	}
	apiCfg.ListenAddr = ""

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	// The first signal starts the orderly stop below, which can take as
	// long as its slowest request or message. From then on the signals
	// have their default action again, so a second one ends the process
	// at once: nothing is lost that a kill would not lose either, since
	// the database recovers its write-ahead log and the stream
	// redelivers what was not acknowledged.
	finished := make(chan struct{})
	defer close(finished)
	go func() {
		select {
		case <-ctx.Done():
			stop()
			slog.Info("stopping; a second Ctrl+C or signal ends the process at once (SIGTERM, if this process was started with SIGINT ignored)")
		case <-finished:
		}
	}()

	defer serviceLog.keepCapped(logCapInterval)()

	// What is opened from here on is closed by the defers in reverse:
	// the storage bus, the services' database handles and the database,
	// the NATS connections, the embedded NATS server. The database
	// therefore closes (on SQLite: its write-ahead log checkpointed
	// into the file) as soon as nothing uses it, before the slower NATS
	// shutdown.

	// The NATS bus: embedded unless an external server is named.
	var ingNC, wrkNC *nats.Conn
	var embedded *natsembed.Server
	if opts.NatsURL == "" {
		embedded, err = natsembed.Start(natsembed.Options{StoreDir: layout.NATS, StreamMaxBytes: ingCfg.StreamMaxBytes})
		if err != nil {
			return err
		}
		defer embedded.Shutdown()
		if ingNC, err = embedded.Connect("flightdeck-ingestion"); err != nil {
			return err
		}
		defer ingNC.Close()
		if wrkNC, err = embedded.Connect("flightdeck-workers"); err != nil {
			return err
		}
		defer wrkNC.Close()
	}

	// One database and one storage bus for the whole process, injected
	// into the three services. On SQLite that is the point: the
	// database holds the file's single writer connection, and the bus
	// is in-process, so a service that opened the file or made a bus
	// for itself would collide with the others' writes and never hear
	// their notifications.
	//
	// Opening it is the first contact with the database: a server that
	// is still starting is waited for, a failure that waiting cannot
	// fix is returned at once (storage.PermanentOpenError).
	connURL, err := connectionURL(database.url)
	if err != nil {
		return err
	}
	db, err := storage.OpenRetry(ctx, connURL, databaseConnectBudget)
	if err != nil {
		return fmt.Errorf("database %s: %w", database.display, err)
	}
	defer func() {
		if err := db.Close(); err != nil {
			slog.Warn("database close", "err", err)
		}
	}()
	// The schema next, once, before any statement of a service or of
	// the token bootstrap runs: the embedded migrations of the backend.
	// A SQLite database a migration is about to change is copied first,
	// the way back to the release before.
	var before *migrationCopy
	if database.backend == storage.SQLite {
		before = copyBeforeMigrating(ctx, database, layout)
	}
	if err := storage.Migrate(ctx, database.url); err != nil {
		return migrateFailed(err, database, layout)
	}
	slog.Info("database schema is current", "backend", database.backend)
	// The planner's statistics after the migrations, so an index one
	// created is analyzed, and before the handle is shared, so every
	// service's read connections plan with them. Nothing writes yet, so
	// it takes as long as the file needs, up to 30 s: a moment when the
	// statistics are current, seconds on a large database read from disk.
	statistics, err := db.GatherStatistics(ctx)
	if err != nil {
		slog.Warn("database statistics not gathered; queries plan without them until the hourly refresh", "err", err)
	}
	// Each service gets a handle of its own on that database, so the
	// dashboard's listing queries cannot take the connections the
	// workers need for every event: on SQLite the handles share the
	// one writer and read through a pool each; on Postgres each is a
	// pool, as each service has when it runs alone.
	var handles [3]*storage.DB
	for i := range handles {
		h, err := db.Share(ctx)
		if err != nil {
			return fmt.Errorf("database %s: %w", database.display, err)
		}
		defer func() { _ = h.Close() }()
		handles[i] = h
	}
	ingDB, wrkDB, apiDB := handles[0], handles[1], handles[2]
	if database.backend == storage.Postgres {
		// Within the process's connection budget (see the constants).
		db.SetMaxOpenConns(postgresRootPoolConns)
		db.SetMaxIdleConns(postgresRootPoolConns)
		perService := postgresServicePoolConns(runtime.NumCPU())
		for _, h := range handles {
			h.SetMaxOpenConns(perService)
			h.SetMaxIdleConns(perService)
		}
	}
	// One bus for the three. On Postgres it notifies through the
	// workers' pool: they publish a notification for nearly every
	// event, as they do through their own pool when they run alone.
	bus := newBus(wrkDB)
	defer func() { _ = bus.Close() }()

	token, err := bootstrap.EnsureToken(ctx, db, secrets, layout.Secrets, dev, supplied)
	if err != nil {
		return err
	}

	ingApp, err := ingestionapp.New(ctx, ingCfg, ingestionapp.Deps{DB: ingDB, Bus: bus, NATS: ingNC})
	if err != nil {
		return err
	}
	apiApp, err := apiapp.New(ctx, apiCfg, apiapp.Deps{DB: apiDB, Bus: bus})
	if err != nil {
		return err
	}
	hosts := router.NewHostPolicy(dev, opts.Domain, opts.AllowedHosts)
	handler := router.New(router.Config{
		API:                apiApp.Handler(),
		Ingest:             ingApp.Handler(),
		UI:                 webui.FS(),
		Token:              token.Token,
		Hosts:              hosts,
		IngestReadTimeout:  ingestionapp.ReadTimeout,
		IngestWriteTimeout: ingestionapp.WriteTimeout,
		APIReadTimeout:     apiapp.ReadTimeout,
	})

	services := []service{
		{name: "ingestion", run: ingApp.Run},
		{name: "query API", run: apiApp.Run},
		{name: "workers", run: func(c context.Context) error {
			return workersapp.Run(c, wrkCfg, workersapp.Deps{DB: wrkDB, Bus: bus, NATS: wrkNC})
		}},
	}
	var srvs []*http.Server
	var serveFns []func() error
	if opts.Domain != "" {
		https, redirect := serve.ACME(opts.Domain, layout.ACME, handler)
		srvs = append(srvs, https, redirect)
		serveFns = append(serveFns,
			func() error { return serveErr("https", https.ServeTLS(lns.https, "", "")) },
			func() error { return serveErr("http redirect", redirect.Serve(lns.redirect)) })
	} else {
		srv := serve.Server(handler)
		srvs = append(srvs, srv)
		serveFns = append(serveFns, func() error { return serveErr("http", srv.Serve(lns.plain)) })
	}

	if dev {
		// On loopback: the address flightdeck connect finds this instance
		// by, written before the start-up block says it serves.
		defer recordInstance(layout.Root, lns.plain.Addr().String(), os.Getpid())()
	}
	printBanner(stdout, opts, dev, token, hosts, layout, database, embedded != nil, before, statistics)
	if dev {
		// Where the coding agents on this machine report, beside serving
		// and never in its way; the first signal cancels it, and the stop
		// waits for it before anything below is closed. In --public and
		// --domain mode no agent's command is started.
		checkCtx, cancelCheck := context.WithCancel(ctx)
		wait := startAgentCheck(checkCtx, agentRegistry(agentEnv), lns.plain.Addr().String(), slog.Default())
		defer func() {
			cancelCheck()
			wait()
		}()
	}
	return supervise(ctx, services, serveFns, func(c context.Context) error {
		apiApp.BeginShutdown()
		var firstErr error
		for _, s := range srvs {
			if err := s.Shutdown(c); err != nil && firstErr == nil {
				firstErr = err
			}
		}
		return firstErr
	}, shutdownTimeout)
}

// database is the database of this run.
type database struct {
	backend storage.Backend
	// url is what the storage module opens and migrates.
	url string
	// path is the SQLite file, absolute; empty on Postgres.
	path string
	// display is how the database is named to the operator: the SQLite
	// file's path, or the Postgres URL with its password masked.
	display string
}

// resolveDatabase turns --database-url into the database of this run:
// the SQLite file in the data dir when none is given, otherwise the URL
// as given. A SQLite path is made absolute and its symbolic links are
// resolved by storage.ResolveSQLitePath, so the lock file, the start-up
// block and the storage module all name the one real file, whatever the
// working directory and whichever name the file was reached by: two
// processes that name one database through different links then contend
// for one lock. The SQLite URL is built by the storage module's own
// helper, which carries the path verbatim: a data dir with spaces, "#",
// "?", "%" or a Windows drive letter names the same file in every one
// of them.
func resolveDatabase(rawURL string, layout datadir.Layout) (database, error) {
	path := layout.Database
	if rawURL != "" {
		backend, err := storage.BackendOf(rawURL)
		if err != nil {
			return database{}, err
		}
		if backend != storage.SQLite {
			return database{backend: backend, url: rawURL, display: storage.MaskURL(rawURL)}, nil
		}
		if path, err = filepath.Abs(storage.SQLitePath(rawURL)); err != nil {
			return database{}, fmt.Errorf("SQLite database path: %w", err)
		}
	}
	// The storage module's resolution, the one its migration lock is
	// keyed on: the file migrated and the file served are one file.
	resolved, err := storage.ResolveSQLitePath(path)
	if err != nil {
		return database{}, fmt.Errorf("SQLite database %s: %w", path, err)
	}
	return database{backend: storage.SQLite, url: storage.SQLiteURL(resolved), path: resolved, display: resolved}, nil
}

// connectionURL is the URL the process's database, and through it every
// service's handle, is opened with. On Postgres it carries the
// connection parameters each service sets on its pool when it runs
// alone: the workers' lock timeout and the query API's jit=off. Every
// pool of the process carries both, and both are safe on all three: a
// statement that waits for a row lock past the lock timeout would
// outlast its caller's own deadline in the other two services as
// well, and the JIT only ever engages for the query API's analytics
// queries. On SQLite the URL is unchanged. The
// migrations run on the plain URL: a migration that waits for a lock
// must wait, not abort halfway.
func connectionURL(rawURL string) (string, error) {
	withLockTimeout, err := workersapp.DatabaseURL(rawURL)
	if err != nil {
		return "", fmt.Errorf("database URL: %w", err)
	}
	return apiapp.DatabaseURL(withLockTimeout), nil
}

// dataDirInUse and databaseInUse turn a lock held by another process
// into the message the operator needs; any other lock error is
// returned as it is.
func dataDirInUse(err error, dir string) error {
	var inUse *datadir.InUseError
	if !errors.As(err, &inUse) {
		return err
	}
	return fmt.Errorf("data dir %s is in use by another flightdeck%s; stop it, or give this one a data dir of its own with --data-dir",
		dir, holder(inUse))
}

func databaseInUse(err error, path string) error {
	var inUse *datadir.InUseError
	if !errors.As(err, &inUse) {
		return err
	}
	return fmt.Errorf("the SQLite database %s is in use by another flightdeck%s; one process serves a SQLite file. "+
		"Stop it, or run several instances on one Postgres database with --database-url postgres://…",
		path, holder(inUse))
}

func holder(e *datadir.InUseError) string {
	if e.PID > 0 {
		return fmt.Sprintf(" (pid %d)", e.PID)
	}
	return ""
}

// service is one of the three in-process services.
type service struct {
	name string
	run  func(context.Context) error
}

// supervise runs the services and the HTTP servers and stops them in
// order when ctx ends or one of them fails: the HTTP servers stop
// accepting and drain their requests first (a request in flight still
// has the services it is calling), then the services are cancelled and
// waited for, each step within timeout. The caller's defers then close
// the storage bus, the database and NATS, which nothing uses any more.
// The error of
// the service or server that failed first is returned; a stop on ctx is
// nil.
func supervise(ctx context.Context, services []service, serveFns []func() error,
	shutdownHTTP func(context.Context) error, timeout time.Duration,
) error {
	// The services' context is not derived from ctx: a signal must not
	// stop them before the HTTP servers have drained.
	svcCtx, cancelServices := context.WithCancel(context.Background())
	defer cancelServices()

	type outcome struct {
		name string
		err  error
	}
	failed := make(chan outcome, len(services)+len(serveFns))
	var wg sync.WaitGroup
	for _, s := range services {
		wg.Add(1)
		go func() {
			defer wg.Done()
			failed <- outcome{s.name, s.run(svcCtx)}
		}()
	}
	for _, fn := range serveFns {
		go func() { failed <- outcome{"http", fn()} }()
	}

	var cause error
	select {
	case <-ctx.Done():
	case o := <-failed:
		if o.err != nil {
			cause = o.err
		} else {
			cause = fmt.Errorf("%s stopped unexpectedly", o.name)
		}
		slog.Error("stopping: a component failed", "component", o.name, "err", o.err)
	}

	// 1. Stop accepting and drain the requests in flight.
	drainCtx, cancelDrain := context.WithTimeout(context.Background(), timeout)
	defer cancelDrain()
	if err := shutdownHTTP(drainCtx); err != nil {
		slog.Warn("http server shutdown", "err", err)
	}
	// 2. Stop the services and wait for them.
	cancelServices()
	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(timeout):
		slog.Warn("services did not stop before the shutdown timeout; closing the database and the bus anyway")
	}
	return cause
}

// serveErr turns a listener's normal close into nil.
func serveErr(name string, err error) error {
	if err == nil || errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return fmt.Errorf("%s server: %w", name, err)
}

// setServiceEnv sets the variables the three services read to the values
// the binary's flags decide. FLIGHTDECK_PORT, the binary's own port
// (--port), is left alone: each app reads it as its own listener's port,
// and that listener is turned off after loading. In development mode the services
// accept the development token; otherwise the variable is cleared so an
// ENVIRONMENT=dev inherited from the shell cannot enable it.
func setServiceEnv(opts cli.Options, databaseURL string, dev bool, secrets *datadir.Secrets) error {
	set := map[string]string{
		// The services' database variable keeps its name; it carries
		// the URL of either backend.
		"FLIGHTDECK_POSTGRES_URL": databaseURL,
		"FLIGHTDECK_JWT_SECRET":   secrets.JWTSecret,
		// Set whatever it is, so a variable the flag overrode does not
		// reach the services.
		cli.OTLPContentEnv: opts.OTLPContent,
	}
	if opts.NatsURL != "" {
		set["FLIGHTDECK_NATS_URL"] = opts.NatsURL
	}
	var unset []string
	if dev {
		set["ENVIRONMENT"] = "dev"
	} else {
		unset = append(unset, "ENVIRONMENT")
	}
	if opts.Metrics {
		// Each service's default port applies; one shared value would
		// make two of the three listeners fail to bind.
		unset = append(unset, "FLIGHTDECK_METRICS_PORT")
	} else {
		set["FLIGHTDECK_METRICS_PORT"] = "0"
	}
	for k, v := range set {
		if err := os.Setenv(k, v); err != nil {
			return fmt.Errorf("set %s: %w", k, err)
		}
	}
	for _, k := range unset {
		if err := os.Unsetenv(k); err != nil {
			return fmt.Errorf("unset %s: %w", k, err)
		}
	}
	return nil
}

func printBanner(w *os.File, opts cli.Options, dev bool, token bootstrap.Result, hosts router.HostPolicy, layout datadir.Layout, db database,
	embedded bool, before *migrationCopy, statistics time.Duration) {
	base, anyInterface := publicURL(opts)
	p := func(format string, a ...any) { _, _ = fmt.Fprintf(w, format, a...) }
	p("\nFlightdeck %s\n\n", version)
	if anyInterface {
		p("  Dashboard   %s   (every interface of this machine: put its name or address in place of %s)\n", base, thisHost)
	} else {
		p("  Dashboard   %s\n", base)
	}
	p("  Ingestion   %s/ingest   (FLIGHTDECK_SERVER for the sensor and the plugin)\n", base)
	switch {
	case dev:
		p("  Token       %s   (development token: the server listens on this machine only)\n", token.Token)
		p("              %s\n", publicHint)
	case token.Source != "":
		p("  Token       supplied by %s   (named %q in Settings)\n", token.Source, bootstrap.SuppliedTokenNameFor(token.Token))
	case token.Minted:
		p("  Token       %s   (minted now, named %q in Settings; kept in %s)\n", token.Token, bootstrap.TokenName, layout.Secrets)
	default:
		p("  Token       %s…   (from %s)\n", token.Token[:min(8, len(token.Token))], layout.Secrets)
	}
	if answered, enforced := hosts.Describe(); enforced {
		p("  Hosts       %s   (a request for any other host name is refused; add names with FLIGHTDECK_ALLOWED_HOSTS)\n", answered)
	} else {
		p("  Hosts       %s   (FLIGHTDECK_ALLOWED_HOSTS limits it to the names this server is reached by)\n", answered)
	}
	p("  Data dir    %s\n", layout.Root)
	if db.backend == storage.SQLite {
		p("  Database    %s   (SQLite)\n", db.display)
	} else {
		p("  Database    %s   (Postgres)\n", db.display)
	}
	if embedded {
		p("  Bus         embedded NATS, store %s\n", layout.NATS)
	} else {
		p("  Bus         NATS at %s\n", storage.MaskURL(opts.NatsURL))
	}
	switch {
	case before == nil:
	case before.Skipped != "":
		p("  Backup      WARNING: %s\n", before.Skipped)
	default:
		p("  Backup      %s   (schema version %d, kept before this start migrated it to %d)\n", before.Copy.Path, before.from, before.to)
	}
	if statistics >= statisticsNoticeAfter {
		p("  Statistics  gathered for the query planner in %s   (once: after an upgrade, or when a table has grown tenfold)\n",
			statistics.Round(100*time.Millisecond))
	}
	p("\nPress Ctrl+C to stop.\n\n")
}

// statisticsNoticeAfter is how long gathering the database's planner
// statistics may take at start before the start-up block says so. When
// they are current it takes about a millisecond; two seconds is past
// any warm gathering of a million events (0.15 s), so the line explains
// a start that read a large database from disk (14 s for a cold file of
// 1,000,000 events) and is absent otherwise.
const statisticsNoticeAfter = 2 * time.Second

// publicHint is the line under the development token in the start-up
// block: how to let other machines in, and what that exposes.
const publicHint = "--public lets other machines in; whoever can reach the server can then read the dashboard token, " +
	"so open it only on a network you trust, or put it behind a proxy that authenticates"

// thisHost stands for the machine's own name or address in the start-up
// block when the binary listens on every interface. The operating
// system's host name is not printed in its place: inside a container it
// is the container's id (a pod's name under Kubernetes), which nothing
// outside the container resolves, and the binary cannot know the name
// or the published port the machine is reached by from outside. The
// placeholder has no space, so the URL stays one word.
const thisHost = "<this-host>"

// publicURL is the address to open in a browser: the domain in TLS
// mode; otherwise the listen address, with localhost for a loopback
// bind and thisHost for a bind on every interface (--public), for which
// anyInterface is true. An address bound to one interface is shown as
// given. cli.Parse gives every listen address a host; one without a
// host is still read as the bind it would be, every interface.
func publicURL(opts cli.Options) (url string, anyInterface bool) {
	if opts.Domain != "" {
		return "https://" + opts.Domain, false
	}
	host, port, err := net.SplitHostPort(opts.Listen)
	if err != nil {
		return "http://" + opts.Listen, false
	}
	switch {
	case host == "" || unspecified(host):
		host, anyInterface = thisHost, true
	case bootstrap.Loopback(opts.Listen):
		host = "localhost"
	}
	return "http://" + net.JoinHostPort(host, port), anyInterface
}

// unspecified reports whether host is the address that binds every
// interface: 0.0.0.0 or ::, in any spelling.
func unspecified(host string) bool {
	ip := net.ParseIP(host)
	return ip != nil && ip.IsUnspecified()
}
