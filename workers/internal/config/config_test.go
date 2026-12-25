package config

import (
	"fmt"
	"os"
	"strings"
	"testing"
)

func TestLoad_OrphanTimeoutHours_DefaultIs24(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_ORPHAN_TIMEOUT_HOURS", "")
	cfg := Load()
	if cfg.OrphanTimeoutHours != 24 {
		t.Errorf("default: want 24, got %d", cfg.OrphanTimeoutHours)
	}
}

func TestLoad_OrphanTimeoutHours_PositiveValueAccepted(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_ORPHAN_TIMEOUT_HOURS", "1")
	cfg := Load()
	if cfg.OrphanTimeoutHours != 1 {
		t.Errorf("explicit 1h: want 1, got %d", cfg.OrphanTimeoutHours)
	}
}

func TestLoad_OrphanTimeoutHours_ZeroPanics(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_ORPHAN_TIMEOUT_HOURS", "0")
	defer func() {
		r := recover()
		if r == nil {
			t.Fatal("expected panic for OrphanTimeoutHours=0; Load returned cleanly")
		}
		msg, ok := r.(string)
		if !ok || !strings.Contains(msg, "must be > 0") {
			t.Errorf("panic message should explain the constraint; got %v", r)
		}
	}()
	Load()
}

func TestLoad_OrphanTimeoutHours_NegativePanics(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_ORPHAN_TIMEOUT_HOURS", "-1")
	defer func() {
		if r := recover(); r == nil {
			t.Fatal("expected panic for OrphanTimeoutHours=-1; Load returned cleanly")
		}
	}()
	Load()
}

func TestLoad_ReconcilerIntervalSecs_DefaultIs60(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_RECONCILER_INTERVAL_SECS", "")
	cfg := Load()
	if cfg.ReconcilerIntervalSecs != 60 {
		t.Errorf("default: want 60, got %d", cfg.ReconcilerIntervalSecs)
	}
}

func TestLoad_ReconcilerIntervalSecs_PositiveValueAccepted(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_RECONCILER_INTERVAL_SECS", "5")
	cfg := Load()
	if cfg.ReconcilerIntervalSecs != 5 {
		t.Errorf("explicit 5s: want 5, got %d", cfg.ReconcilerIntervalSecs)
	}
}

func TestLoad_ReconcilerIntervalSecs_ZeroPanics(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_RECONCILER_INTERVAL_SECS", "0")
	defer func() {
		r := recover()
		if r == nil {
			t.Fatal("expected panic for ReconcilerIntervalSecs=0; Load returned cleanly")
		}
		msg, ok := r.(string)
		if !ok || !strings.Contains(msg, "must be > 0") {
			t.Errorf("panic message should explain the constraint; got %v", r)
		}
	}()
	Load()
}

func TestLoad_ReconcilerIntervalSecs_AboveAnHourPanics(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_RECONCILER_INTERVAL_SECS", "3601")
	defer func() {
		r := recover()
		if r == nil {
			t.Fatal("expected panic for ReconcilerIntervalSecs=3601; Load returned cleanly")
		}
		msg, ok := r.(string)
		if !ok || !strings.Contains(msg, "at most 3600") {
			t.Errorf("panic message should explain the constraint; got %v", r)
		}
	}()
	Load()
}

func TestLoad_ReconcilerIntervalSecs_NegativePanics(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_RECONCILER_INTERVAL_SECS", "-1")
	defer func() {
		if r := recover(); r == nil {
			t.Fatal("expected panic for ReconcilerIntervalSecs=-1; Load returned cleanly")
		}
	}()
	Load()
}

func TestLoad_MetricsPort_DefaultIs9102(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_METRICS_PORT", "")
	cfg := Load()
	if cfg.MetricsPort != defaultMetricsPort || defaultMetricsPort != 9102 {
		t.Errorf("default: want 9102, got %d", cfg.MetricsPort)
	}
}

func TestLoad_MetricsPort_ZeroTurnsListenerOff(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	t.Setenv("FLIGHTDECK_METRICS_PORT", "0")
	if cfg := Load(); cfg.MetricsPort != 0 {
		t.Errorf("explicit 0: want 0, got %d", cfg.MetricsPort)
	}
}

func TestLoad_MetricsPort_OutOfRangePanics(t *testing.T) {
	for _, raw := range []string{"-1", "65536"} {
		t.Run(raw, func(t *testing.T) {
			t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
			t.Setenv("FLIGHTDECK_METRICS_PORT", raw)
			defer func() {
				r := recover()
				if r == nil {
					t.Fatalf("expected panic for FLIGHTDECK_METRICS_PORT=%s; Load returned cleanly", raw)
				}
				if msg, ok := r.(string); !ok || !strings.Contains(msg, "FLIGHTDECK_METRICS_PORT must be between 0") {
					t.Errorf("panic message should explain the range; got %v", r)
				}
			}()
			Load()
		})
	}
}

// OTLP content is stored when declared unless the operator turned it off,
// and a value that is neither refuses the start, naming both, as in
// ingestion: a typo must not leave content on.
func TestLoad_OTLPContent(t *testing.T) {
	t.Setenv("FLIGHTDECK_POSTGRES_URL", "postgres://test")
	load := func() (got, refusal string) {
		defer func() {
			if r := recover(); r != nil {
				refusal = fmt.Sprint(r)
			}
		}()
		return Load().OTLPContent, ""
	}
	t.Setenv("FLIGHTDECK_OTLP_CONTENT", "")
	if err := os.Unsetenv("FLIGHTDECK_OTLP_CONTENT"); err != nil {
		t.Fatal(err)
	}
	if got, refusal := load(); got != OTLPContentDeclared || refusal != "" {
		t.Errorf("unset: %q, refusal %q", got, refusal)
	}
	for raw, want := range map[string]string{"": OTLPContentDeclared, "declared": OTLPContentDeclared, "off": OTLPContentOff} {
		t.Setenv("FLIGHTDECK_OTLP_CONTENT", raw)
		if got, refusal := load(); got != want || refusal != "" {
			t.Errorf("%q: %q, refusal %q, want %q", raw, got, refusal, want)
		}
	}
	for _, raw := range []string{"of", "OFF", "false", "none", " off"} {
		t.Setenv("FLIGHTDECK_OTLP_CONTENT", raw)
		got, refusal := load()
		for _, part := range []string{"FLIGHTDECK_OTLP_CONTENT", `"declared"`, `"off"`, fmt.Sprintf("%q", raw)} {
			if !strings.Contains(refusal, part) {
				t.Errorf("%q: loaded %q, refusal %q does not name %s", raw, got, refusal, part)
			}
		}
	}
}
