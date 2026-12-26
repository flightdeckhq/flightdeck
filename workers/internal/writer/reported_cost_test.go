package writer

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"math"
	"math/rand"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/storage"
	"github.com/flightdeckhq/flightdeck/storage/storagetest"
	"github.com/flightdeckhq/flightdeck/workers/internal/logcap"
)

// reportedCosts are costs a client could send and what is stored of
// each; nil means the event is stored without a cost.
var reportedCosts = []struct {
	name string
	cost float64
	want *float64
}{
	{"zero", 0, amount(0)},
	{"fewer places than are kept", 0.0125, amount(0.0125)},
	{"exactly eight places", 0.12345678, amount(0.12345678)},
	{"a half, from a Claude Code export", 0.000962585, amount(0.00096259)},
	{"just under that half", 0.00096258499999, amount(0.00096258)},
	{"just over that half", 0.00096258500001, amount(0.00096259)},
	// Halves that math.Round(v*1e8)/1e8 rounds down.
	{"a half whose product with 1e8 falls short", 0.000000295, amount(0.0000003)},
	{"another such half", 1.000000015, amount(1.00000002)},
	{"a half after an even digit", 0.000000025, amount(0.00000003)},
	{"a half that carries", 0.999999995, amount(1)},
	{"the smallest half", 0.000000005, amount(0.00000001)},
	{"just under the smallest half", 0.00000000499999, amount(0)},
	{"far below what is kept", 1e-300, amount(0)},
	{"the smallest float", math.SmallestNonzeroFloat64, amount(0)},
	{"a large amount", 123456.789012345, amount(123456.78901235)},
	{"the largest amount held", 999_999.99999999, amount(999_999.99999999)},
	{"rounds down to the largest amount", 999_999.999999994, amount(999_999.99999999)},
	{"rounds up to one million", 999_999.999999996, nil},
	{"one million", 1_000_000, nil},
	{"the largest float", math.MaxFloat64, nil},
	{"infinity", math.Inf(1), nil},
	{"not a number", math.NaN(), nil},
	// Ingestion refuses a negative cost; the rounding is symmetric.
	{"a negative half", -0.000000295, amount(-0.0000003)},
	{"a negative amount that rounds to zero", -0.000000001, amount(0)},
}

func amount(v float64) *float64 { return &v }

func sameAmount(a, b *float64) bool {
	if a == nil || b == nil {
		return a == b
	}
	return *a == *b
}

func showAmount(v *float64) any {
	if v == nil {
		return nil
	}
	return *v
}

// insertCosts stores one event per reportedCosts entry on db and returns
// each one's cost as the API reads it, after checking it and its source.
func insertCosts(t *testing.T, db *storage.DB) []*float64 {
	t.Helper()
	ctx := context.Background()
	w, _ := newTestWriter(db)
	sessionID := testSession(t, db)
	got := make([]*float64, len(reportedCosts))
	for i, tc := range reportedCosts {
		id, err := w.InsertEvent(ctx, EventRow{
			SessionID: sessionID, Flavor: "writer-test", EventType: "post_call",
			CostReported: &tc.cost, CostSource: "agent", OccurredAt: time.Now().UTC(),
		})
		if err != nil {
			t.Errorf("%s: %s: the event was not stored: %v", db.Backend, tc.name, err)
			continue
		}
		var source *string
		if err := db.Reader().QueryRowContext(ctx,
			`SELECT CAST(cost_reported AS DOUBLE PRECISION), cost_source FROM events WHERE id = $1`, id,
		).Scan(&got[i], &source); err != nil {
			t.Fatalf("%s: %s: %v", db.Backend, tc.name, err)
		}
		if !sameAmount(got[i], tc.want) {
			t.Errorf("%s: %s: %v stored as %v, want %v", db.Backend, tc.name, tc.cost, showAmount(got[i]), showAmount(tc.want))
		}
		if (source != nil) != (tc.want != nil) {
			t.Errorf("%s: %s: cost_source set = %v, want it set exactly when the cost is", db.Backend, tc.name, source != nil)
		}
	}
	return got
}

// The same reported cost reads back the same from both databases.
func TestInsertEvent_ReportedCostIsTheSameOnBothBackends(t *testing.T) {
	sq := insertCosts(t, storagetest.OpenSQLite(t))
	if os.Getenv(storagetest.PostgresURLEnv) == "" {
		t.Skipf("%s unset: the SQLite half ran; the Postgres half and the comparison need a database", storagetest.PostgresURLEnv)
	}
	pg := insertCosts(t, storagetest.OpenPostgres(t))
	for i, tc := range reportedCosts {
		if !sameAmount(sq[i], pg[i]) {
			t.Errorf("%s: SQLite returns %v, Postgres %v", tc.name, showAmount(sq[i]), showAmount(pg[i]))
		}
	}
}

// An event whose cost cannot be stored keeps its captured content, and
// one log line names its session. The line is written before the
// database can refuse the row, so the id on it is capped.
func TestInsertEventWithContent_LogsTheCostItDrops(t *testing.T) {
	each(t, func(t *testing.T, db *storage.DB) {
		ctx := context.Background()
		w, _ := newTestWriter(db)
		sessionID := testSession(t, db)
		var logs bytes.Buffer
		previous := slog.Default()
		slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
		t.Cleanup(func() { slog.SetDefault(previous) })
		// insert stores a call of the given cost with content and returns
		// the warnings it logged.
		insert := func(sessionID string, cost float64) (string, []string, error) {
			logs.Reset()
			id, err := w.InsertEventWithContent(ctx, EventRow{
				SessionID: sessionID, Flavor: "writer-test", EventType: "post_call", HasContent: true,
				CostReported: &cost, CostSource: "provider", OccurredAt: time.Now().UTC(),
			}, json.RawMessage(`{"provider":"openai","model":"m","messages":[{"role":"user","content":"hi"}],"response":{}}`))
			var warned []string
			for _, line := range strings.Split(logs.String(), "\n") {
				if strings.Contains(line, "reported cost does not fit its column") {
					warned = append(warned, line)
				}
			}
			return id, warned, err
		}

		id, warned, err := insert(sessionID, costReportedLimit)
		if err != nil {
			t.Fatalf("the event was not stored: %v", err)
		}
		if len(warned) != 1 || !strings.Contains(warned[0], "session_id="+sessionID) {
			t.Errorf("logged %q, want one line naming session %s", warned, sessionID)
		}
		var cost *float64
		var contents int
		if err := db.Reader().QueryRowContext(ctx, `
			SELECT CAST(cost_reported AS DOUBLE PRECISION),
			       (SELECT COUNT(*) FROM event_content WHERE event_id = events.id)
			FROM events WHERE id = $1`, id).Scan(&cost, &contents); err != nil {
			t.Fatal(err)
		}
		if cost != nil || contents != 1 {
			t.Errorf("stored cost %v and %d content rows, want no cost and 1", showAmount(cost), contents)
		}

		if _, warned, err := insert(sessionID, 0.000962585); err != nil || len(warned) != 0 {
			t.Errorf("a cost that fits: logged %q, err %v; want neither", warned, err)
		}

		malformed := strings.Repeat("s", 1<<20)
		if _, warned, err = insert(malformed, costReportedLimit); err == nil {
			t.Error("an event of a malformed session id was stored")
		}
		// The capped id and a few short keys.
		if len(warned) != 1 || len(warned[0]) > logcap.MaxID+512 {
			t.Errorf("logged %d lines, the first %.200q; want one with the id capped", len(warned), warned)
		}
	})
}

// roundingSamples is how many generated costs are compared with
// Postgres' rounding: enough that scaling by 1e8 instead gets over a
// hundred of them wrong, in well under a second.
const roundingSamples = 5000

// storedCost rounds as Postgres itself does, for costs with nine to
// thirteen places, half of them exact halves in the ninth.
func TestStoredCost_RoundsAsPostgresDoes(t *testing.T) {
	db := storagetest.OpenPostgres(t)
	r := rand.New(rand.NewSource(1)) // a fixed seed: a failure repeats
	costs := make([]float64, roundingSamples)
	for i := range costs {
		units := math.Floor(math.Pow(10, 1+r.Float64()*9)) // of 1e-8 dollars
		if i%2 == 0 {
			costs[i] = (units*10 + 5) / 1e9
		} else {
			costs[i] = (units*1e5 + float64(r.Intn(1e5))) / 1e13
		}
	}
	rows, err := db.Reader().QueryContext(context.Background(), `
		SELECT c, CAST(CAST(CAST(c AS TEXT) AS NUMERIC(14, 8)) AS DOUBLE PRECISION)
		FROM unnest($1::float8[]) AS c`, costs)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = rows.Close() }()
	n := 0
	for ; rows.Next(); n++ {
		var cost, want float64
		if err := rows.Scan(&cost, &want); err != nil {
			t.Fatal(err)
		}
		if got := storedCost(&cost); got == nil || *got != want {
			t.Errorf("storedCost(%v) = %v, Postgres rounds it to %v", cost, showAmount(got), want)
		}
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	if n != roundingSamples {
		t.Errorf("compared %d costs, want %d", n, roundingSamples)
	}
}
