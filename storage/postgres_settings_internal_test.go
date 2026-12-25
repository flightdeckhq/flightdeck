package storage

import (
	"errors"
	"strings"
	"testing"
)

func TestWithPostgresSetting_KeepsTheRestOfTheURLByteForByte(t *testing.T) {
	for in, want := range map[string]string{
		"postgres://u:p@h/db":                 "postgres://u:p@h/db?jit=off",
		"postgres://u:p@h/db?":                "postgres://u:p@h/db?jit=off",
		"postgres://u:p@h/db?sslmode=disable": "postgres://u:p@h/db?sslmode=disable&jit=off",
		// An empty value is no choice; pgx reads the last of two.
		"postgres://u:p@h/db?jit=": "postgres://u:p@h/db?jit=&jit=off",
		// Percent-encoding, "+" and the order of the parameters stay.
		"postgres://u:p%40%2B@h/db?options=-c%20search_path%3Da%2Cb%20-c%20work_mem%3D64MB&application_name=a+b": "postgres://u:p%40%2B@h/db?options=-c%20search_path%3Da%2Cb%20-c%20work_mem%3D64MB&application_name=a+b&jit=off",
		"postgres://h1:5432,h2:5433/db?target_session_attrs=any":                                                 "postgres://h1:5432,h2:5433/db?target_session_attrs=any&jit=off",
		// A setting whose name only contains the wanted one.
		"postgres://h/db?options=-c%20jit_above_cost%3D5": "postgres://h/db?options=-c%20jit_above_cost%3D5&jit=off",
	} {
		if got, err := WithPostgresSetting(in, "jit", "off"); err != nil || got != want {
			t.Errorf("WithPostgresSetting(%q)\n got %q, %v\nwant %q", in, got, err, want)
		}
	}
}

// A value the operator chose is kept, wherever in the URL it stands.
func TestWithPostgresSetting_KeepsTheOperatorsValue(t *testing.T) {
	for _, query := range []string{
		"lock_timeout=100",
		"sslmode=disable&LOCK_TIMEOUT=100",
		"options=-c%20lock_timeout%3D100",
		"options=-clock_timeout%3D100",
		"options=--lock-timeout%3D100",
		"options=-c%20jit%3Don%20-c%20Lock_Timeout%3D100",
	} {
		in := "postgres://u:p@h/db?" + query
		if got, err := WithPostgresSetting(in, "lock_timeout", "8000"); err != nil || got != in {
			t.Errorf("WithPostgresSetting(%q) = %q, %v; want it unchanged", in, got, err)
		}
	}
}

func TestWithPostgresSetting_RefusesAnUnparsableURLWithoutQuotingIt(t *testing.T) {
	_, err := WithPostgresSetting("postgres://u:s3cret pass@h/db%zz", "jit", "off")
	if !errors.Is(err, ErrInvalidURL) || strings.Contains(err.Error(), "s3cret") {
		t.Fatalf("err = %v, want ErrInvalidURL without the password", err)
	}
}

// PgBouncer refuses a connection whose startup packet holds a parameter
// it does not track, so Flightdeck's own settings stay out of it; the
// operator's parameters go in, decoded as libpq decodes them.
func TestPostgresConfig_KeepsFlightdecksSettingsOutOfTheStartupPacket(t *testing.T) {
	cfg, err := postgresConfig("postgres://u:p@h/db?options=-c%20search_path%3Da%20-c%20work_mem%3D64MB&jit=off&LOCK_TIMEOUT=8000&application_name=fd")
	if err != nil {
		t.Fatal(err)
	}
	for key := range cfg.RuntimeParams {
		if strings.EqualFold(key, "jit") || strings.EqualFold(key, "lock_timeout") {
			t.Errorf("the startup packet carries %s", key)
		}
	}
	if got, want := cfg.RuntimeParams["options"], "-c search_path=a -c work_mem=64MB"; got != want {
		t.Errorf("options = %q, want %q", got, want)
	}
	if got := cfg.RuntimeParams["application_name"]; got != "fd" {
		t.Errorf("application_name = %q, want fd", got)
	}
	if cfg.AfterConnect == nil {
		t.Error("nothing sets jit and lock_timeout after connecting")
	}
}
