package processor

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/flightdeckhq/flightdeck/workers/internal/consumer"
	"github.com/flightdeckhq/flightdeck/workers/internal/metrics"
	"github.com/flightdeckhq/flightdeck/workers/internal/writer"
)

// The stream sequence the consumer would stamp on the session_end.
const testEndSeq uint64 = 101

// scriptedSession stands in for the database: lookup answers with the
// scripted state, insert records the sequence it was given and answers
// with the scripted outcome. Either can fail. lookups counts the reads of
// the row's state. owner reports the row as owned by an agent, so no
// claim runs, and records each read.
type scriptedSession struct {
	state      sessionLookup
	outcome    writer.EndOutcome
	lookupErr  error
	insertErr  error
	lookups    int
	inserted   []uint64
	ownerReads []string
}

func (s *scriptedSession) insert(_ context.Context, _ writer.EventRow, _ json.RawMessage, closedSeq uint64, _ time.Time) (string, writer.EndOutcome, error) {
	s.inserted = append(s.inserted, closedSeq)
	if s.insertErr != nil {
		return "", 0, s.insertErr
	}
	return "stored-end", s.outcome, nil
}

func (s *scriptedSession) lookup(context.Context, string) (sessionLookup, error) {
	s.lookups++
	if s.lookupErr != nil {
		return sessionLookupMissing, s.lookupErr
	}
	return s.state, nil
}

func (s *scriptedSession) owner(_ context.Context, sessionID string) (bool, error) {
	s.ownerReads = append(s.ownerReads, sessionID)
	return false, nil
}

func (s *scriptedSession) processor() *SessionProcessor {
	return &SessionProcessor{lookupSession: s.lookup, insertEnd: s.insert, readOwner: s.owner}
}

func sessionEndEvent(finalDelivery bool) consumer.EventPayload {
	return consumer.EventPayload{
		SessionID:     "7a3afb1b-232a-4dd8-a2ea-6886224bbb54",
		Flavor:        "test-agent",
		EventType:     "session_end",
		Timestamp:     "2026-10-20T10:51:22Z",
		StreamSeq:     testEndSeq,
		FinalDelivery: finalDelivery,
	}
}

// A session_end as clients send it carries the agent identity. The end
// path looks for the row once, reads its owner once it has found it (to
// claim a parent stub no agent owns), and never for an end that found
// none or could not look. It stores nothing itself.
func TestHandleSessionEnd_ReadsTheOwnerOnlyOnceTheRowExists(t *testing.T) {
	cases := []struct {
		name      string
		session   *scriptedSession
		final     bool
		wantErr   error
		wantReads int
	}{
		{"open row", &scriptedSession{state: sessionLookupOpen}, false, nil, 1},
		{"closed row", &scriptedSession{state: sessionLookupClosed}, false, nil, 1},
		{"missing row, redelivery", &scriptedSession{state: sessionLookupMissing}, false, consumer.ErrRetryLater, 0},
		{"missing row, final delivery", &scriptedSession{state: sessionLookupMissing}, true, ErrEventDropped, 0},
		{"lookup error", &scriptedSession{lookupErr: errors.New("connection reset")}, false, nil, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			metrics.Reset()
			e := sessionEndEvent(tc.final)
			e.AgentID = "0a1f6f0e-31b7-5e7a-9e1c-2b6d6c3c9d10"
			e.AgentType = "coding"
			e.ClientType = "claude_code"
			e.AgentName = "alice@Build-01"
			e.User = "alice"
			e.Hostname = "Build-01"

			err := tc.session.processor().HandleSessionEnd(context.Background(), e)
			switch {
			case tc.session.lookupErr != nil:
				if err == nil {
					t.Fatal("expected the lookup error to propagate")
				}
			case !errors.Is(err, tc.wantErr):
				t.Fatalf("err = %v, want %v", err, tc.wantErr)
			}
			if tc.session.lookups != 1 || len(tc.session.inserted) != 0 {
				t.Errorf("%d lookups and %d stores, want one lookup and no store", tc.session.lookups, len(tc.session.inserted))
			}
			if len(tc.session.ownerReads) != tc.wantReads {
				t.Fatalf("owner read %d times, want %d", len(tc.session.ownerReads), tc.wantReads)
			}
			if tc.wantReads > 0 && tc.session.ownerReads[0] != e.SessionID {
				t.Fatalf("owner read for %s, want %s", tc.session.ownerReads[0], e.SessionID)
			}
		})
	}
}

// What the end did to its row decides whether the run's policy state
// goes (closed) and which counter says why nothing was closed.
func TestStoreSessionEnd_ReportsWhatTheEndDid(t *testing.T) {
	cases := []struct {
		name                  string
		outcome               writer.EndOutcome
		closed                bool
		duplicate, superseded uint64
	}{
		{"closed the row", writer.EndClosed, true, 0, 0},
		{"the row was closed already", writer.EndDuplicate, false, 1, 0},
		{"the row was opened by a later start", writer.EndSuperseded, false, 0, 1},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			metrics.Reset()
			s := &scriptedSession{outcome: tc.outcome}
			id, closed, err := s.processor().StoreSessionEnd(context.Background(), sessionEndEvent(false), writer.EventRow{}, false)
			if err != nil || id != "stored-end" || closed != tc.closed {
				t.Fatalf("id = %q, closed = %v, err = %v; want the stored end's id, %v, nil", id, closed, err, tc.closed)
			}
			if len(s.inserted) != 1 || s.inserted[0] != testEndSeq {
				t.Errorf("stored with sequences %v, want one store with %d", s.inserted, testEndSeq)
			}
			if s.lookups != 0 {
				t.Errorf("storing the end looked the row up %d times more", s.lookups)
			}
			got := metrics.Snapshot()
			if got[metrics.ReasonClosedSessionSkip] != tc.duplicate || got[metrics.ReasonSupersededSessionEnd] != tc.superseded {
				t.Errorf("closed_session_skip = %d, superseded_session_end = %d; want %d and %d",
					got[metrics.ReasonClosedSessionSkip], got[metrics.ReasonSupersededSessionEnd], tc.duplicate, tc.superseded)
			}
		})
	}
}

func TestHandleSessionEnd_AsksForRedeliveryWhileTheRowIsMissing(t *testing.T) {
	metrics.Reset()
	s := &scriptedSession{state: sessionLookupMissing}

	err := s.processor().HandleSessionEnd(context.Background(), sessionEndEvent(false))
	if !errors.Is(err, consumer.ErrRetryLater) {
		t.Fatalf("expected ErrRetryLater while the session_start may still land, got %v", err)
	}
	if got := metrics.Snapshot()[metrics.ReasonOrphanSessionEnd]; got != 0 {
		t.Fatalf("a retry is not an orphan drop, counter=%d", got)
	}
}

func TestHandleSessionEnd_DropsAnOrphanOnTheFinalDelivery(t *testing.T) {
	metrics.Reset()
	s := &scriptedSession{state: sessionLookupMissing}

	err := s.processor().HandleSessionEnd(context.Background(), sessionEndEvent(true))
	if !errors.Is(err, ErrEventDropped) {
		t.Fatalf("expected ErrEventDropped for an orphan session_end, got %v", err)
	}
	if got := metrics.Snapshot()[metrics.ReasonOrphanSessionEnd]; got != 1 {
		t.Fatalf("expected one orphan_session_end drop, got %d", got)
	}
}

func TestStoreSessionEnd_PropagatesAnInsertError(t *testing.T) {
	metrics.Reset()
	boom := errors.New("connection reset by peer")
	s := &scriptedSession{insertErr: boom}

	_, closed, err := s.processor().StoreSessionEnd(context.Background(), sessionEndEvent(true), writer.EventRow{}, false)
	if closed || !errors.Is(err, boom) {
		t.Fatalf("closed = %v, err = %v; want the database error so the consumer NAKs", closed, err)
	}
	if errors.Is(err, ErrEventDropped) || errors.Is(err, consumer.ErrRetryLater) {
		t.Fatalf("a database error must read as neither an orphan nor a retry: %v", err)
	}
	if got := metrics.Snapshot(); got[metrics.ReasonClosedSessionSkip]+got[metrics.ReasonSupersededSessionEnd] != 0 {
		t.Errorf("a failed end was counted as one that closed nothing: %v", got)
	}
}

func TestHandleSessionEnd_PropagatesALookupError(t *testing.T) {
	metrics.Reset()
	boom := errors.New("connection reset by peer")
	s := &scriptedSession{lookupErr: boom}

	err := s.processor().HandleSessionEnd(context.Background(), sessionEndEvent(true))
	if !errors.Is(err, boom) {
		t.Fatalf("expected the lookup error so the consumer NAKs, got %v", err)
	}
	if got := metrics.Snapshot()[metrics.ReasonOrphanSessionEnd]; got != 0 {
		t.Fatalf("expected no orphan drop on a lookup error, got %d", got)
	}
}

// Process must turn ErrEventDropped into a nil return before it reaches
// the event insert. The processor's writer and pool are nil here, so
// any attempt to insert would panic and fail the test.
func TestProcess_AcksADroppedSessionEndWithoutInsertingIt(t *testing.T) {
	metrics.Reset()
	s := &scriptedSession{state: sessionLookupMissing}
	p := &Processor{session: s.processor()}

	if err := p.Process(context.Background(), sessionEndEvent(true)); err != nil {
		t.Fatalf("expected a clean ACK (nil) for a dropped session_end, got %v", err)
	}
	if got := metrics.Snapshot()[metrics.ReasonOrphanSessionEnd]; got != 1 {
		t.Fatalf("expected one orphan_session_end drop, got %d", got)
	}
	if len(s.inserted) != 0 {
		t.Fatalf("a dropped end was stored %d times", len(s.inserted))
	}
}

func TestProcess_PassesARetryRequestToTheConsumer(t *testing.T) {
	metrics.Reset()
	s := &scriptedSession{state: sessionLookupMissing}
	p := &Processor{session: s.processor()}

	err := p.Process(context.Background(), sessionEndEvent(false))
	if !errors.Is(err, consumer.ErrRetryLater) {
		t.Fatalf("expected ErrRetryLater to reach the consumer unchanged, got %v", err)
	}
	if len(s.inserted) != 0 {
		t.Fatalf("an end waiting for its row was stored %d times", len(s.inserted))
	}
}
