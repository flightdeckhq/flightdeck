package storage

import (
	"context"
	"database/sql"
	"fmt"
	"net/url"
	"regexp"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/stdlib"
)

// postgresSessionSettings are the Postgres settings Flightdeck gives its
// own connections (WithPostgresSetting). Named in a URL, each is set with
// set_config once the connection is up instead of being sent in the
// startup packet: PgBouncer refuses a connection whose startup packet
// holds a parameter it does not track, and it tracks neither of these,
// so sent at startup they would keep the services from connecting
// through one with its default settings. Every other parameter of the
// URL is the operator's and goes into the startup packet, as pgx sends
// it.
var postgresSessionSettings = []string{"jit", "lock_timeout"}

// optionsSetting matches one setting of a Postgres `options` value: -c
// name=value, -cname=value or --name=value.
var optionsSetting = regexp.MustCompile(`(?:^|\s)(?:-c\s*|--)([A-Za-z0-9_.-]+)=`)

// WithPostgresSetting returns the Postgres URL rawURL with name=value
// added to its query, unless the URL already gives the setting a value,
// as a parameter of its own or inside `options` (options=-c%20jit%3Don):
// what the operator chose is kept. name must be one of
// postgresSessionSettings, which Open applies to every connection.
//
// The rest of the URL is returned byte for byte. pgx decodes a URL as
// libpq does, where "+" is a plus sign and a space is only ever %20, so
// a query rebuilt with url.Values.Encode, which writes a space as "+",
// would reach the server as "-c+jit=on" and end the connection.
//
// A URL that does not parse is refused with ErrInvalidURL, which does
// not quote it.
func WithPostgresSetting(rawURL, name, value string) (string, error) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return "", ErrInvalidURL
	}
	if postgresQuerySets(u.RawQuery, name) {
		return rawURL, nil
	}
	separator := "&"
	switch {
	case !strings.Contains(rawURL, "?"):
		separator = "?"
	case strings.HasSuffix(rawURL, "?"), strings.HasSuffix(rawURL, "&"):
		separator = ""
	}
	return rawURL + separator + name + "=" + url.PathEscape(value), nil
}

// postgresQuerySets reports whether a connection URL's raw query gives
// the Postgres setting name a value. Setting names are case-insensitive,
// and in `options` a dash stands for an underscore, as Postgres reads
// them. A pair that does not decode is left for pgx to refuse.
func postgresQuerySets(rawQuery, name string) bool {
	for pair := range strings.SplitSeq(rawQuery, "&") {
		rawKey, rawValue, _ := strings.Cut(pair, "=")
		key, err := url.PathUnescape(rawKey)
		if err != nil {
			continue
		}
		value, err := url.PathUnescape(rawValue)
		if err != nil {
			continue
		}
		if strings.EqualFold(key, name) && value != "" {
			return true
		}
		if key != "options" {
			continue
		}
		for _, setting := range optionsSetting.FindAllStringSubmatch(value, -1) {
			if strings.EqualFold(strings.ReplaceAll(setting[1], "-", "_"), name) {
				return true
			}
		}
	}
	return false
}

// postgresConfig parses a Postgres URL into the configuration every
// connection of this package is opened with: postgresSessionSettings
// leave the startup packet and are set right after it.
func postgresConfig(rawURL string) (*pgx.ConnConfig, error) {
	cfg, err := pgx.ParseConfig(rawURL)
	if err != nil {
		return nil, err
	}
	var calls []string
	var args [][]byte
	for _, name := range postgresSessionSettings {
		for key, value := range cfg.RuntimeParams {
			if !strings.EqualFold(key, name) {
				continue
			}
			delete(cfg.RuntimeParams, key)
			args = append(args, []byte(name), []byte(value))
			calls = append(calls, fmt.Sprintf("set_config($%d, $%d, false)", len(args)-1, len(args)))
		}
	}
	if len(calls) == 0 {
		return cfg, nil
	}
	statement := "SELECT " + strings.Join(calls, ", ")
	cfg.AfterConnect = func(ctx context.Context, conn *pgconn.PgConn) error {
		if _, err := conn.ExecParams(ctx, statement, args, nil, nil, nil).Close(); err != nil {
			return fmt.Errorf("connection settings: %w", err)
		}
		return nil
	}
	return cfg, nil
}

// openPostgresHandle returns a database/sql handle whose connections are
// opened with postgresConfig. It opens none itself. The URL is parsed
// once here, so that a bad one is refused at once, and again for each
// connection: parsing also reads the files the URL or the environment
// names (passfile, service file, certificates), and a password or
// certificate rotated in one of them must reach the next connection
// without a restart.
func openPostgresHandle(rawURL string) (*sql.DB, error) {
	cfg, err := postgresConfig(rawURL)
	if err != nil {
		return nil, err
	}
	return stdlib.OpenDB(*cfg, stdlib.OptionBeforeConnect(func(_ context.Context, next *pgx.ConnConfig) error {
		fresh, err := postgresConfig(rawURL)
		if err != nil {
			return err
		}
		*next = *fresh
		return nil
	})), nil
}
