package handlers

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	collogs "go.opentelemetry.io/proto/slim/otlp/collector/logs/v1"
)

const (
	// noLargePlaceWait is the gate's wait in tests that expect no place.
	noLargePlaceWait = 10 * time.Millisecond
	// largePlaceTestWait is the wait in tests that expect one: longer than
	// any of them can take, so a request that never gets it fails the test.
	largePlaceTestWait = time.Minute
)

// largeBodyPlaces replaces the process-wide gate of large bodies for the
// test and, at its end, checks that every place was given back.
func largeBodyPlaces(t *testing.T, wait time.Duration) *otlpGate {
	t.Helper()
	saved := otlpLargeBodies
	gate := newOTLPGate(otlpLargeBodyPlaces, wait)
	otlpLargeBodies = gate
	t.Cleanup(func() {
		otlpLargeBodies = saved
		if n := len(gate.slots); n != 0 {
			t.Errorf("%d place(s) for large bodies still taken", n)
		}
	})
	return gate
}

// paddedJSON is an empty export of exactly size bytes.
func paddedJSON(size int) []byte {
	b := bytes.Repeat([]byte(" "), size)
	copy(b, "{}")
	return b
}

// gzipOfSize is a gzip body of exactly size bytes that inflates to an
// empty export: its data is stored, not compressed.
func gzipOfSize(t *testing.T, size int) []byte {
	t.Helper()
	plain := size
	for range 8 {
		var buf bytes.Buffer
		zw, err := gzip.NewWriterLevel(&buf, gzip.NoCompression)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := zw.Write(paddedJSON(plain)); err != nil {
			t.Fatal(err)
		}
		if err := zw.Close(); err != nil {
			t.Fatal(err)
		}
		if buf.Len() == size {
			return buf.Bytes()
		}
		plain -= buf.Len() - size
	}
	t.Fatalf("no stored gzip stream of %d bytes", size)
	return nil
}

// otlpLogsRequestOf is a JSON logs export of body, sent with its
// Content-Length or chunked.
func otlpLogsRequestOf(body io.Reader, length int64, gz bool) *http.Request {
	req := httptest.NewRequest(http.MethodPost, "/v1/logs", body)
	req.ContentLength = length
	req.Header.Set("Authorization", "Bearer tok")
	req.Header.Set("Content-Type", otlpMediaJSON)
	if gz {
		req.Header.Set("Content-Encoding", "gzip")
	}
	return req
}

func serveOTLP(h http.Handler, req *http.Request) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	return w
}

// Each limit, just under, at and just over it, with a Content-Length and
// chunked.
func TestOTLPBodySizeLimits(t *testing.T) {
	const mib = 1 << 20
	h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, UnmappedDialect{}, nil)
	for _, tc := range []struct {
		name   string
		body   []byte
		gz     bool
		status int
	}{
		{"plain, 4 MiB", paddedJSON(4 * mib), false, http.StatusOK},
		{"plain, over 4 MiB", paddedJSON(4*mib + 1), false, http.StatusOK},
		{"plain, 15 MiB", paddedJSON(15 * mib), false, http.StatusOK},
		{"plain, under 16 MiB", paddedJSON(16*mib - 1), false, http.StatusOK},
		{"plain, 16 MiB", paddedJSON(16 * mib), false, http.StatusOK},
		{"plain, over 16 MiB", paddedJSON(16*mib + 1), false, http.StatusRequestEntityTooLarge},
		{"plain, 17 MiB", paddedJSON(17 * mib), false, http.StatusRequestEntityTooLarge},
		{"gzip, under 4 MiB", gzipOfSize(t, 4*mib-1), true, http.StatusOK},
		{"gzip, 4 MiB", gzipOfSize(t, 4*mib), true, http.StatusOK},
		{"gzip, over 4 MiB", gzipOfSize(t, 4*mib+1), true, http.StatusRequestEntityTooLarge},
		{"gzip, inflating to under 16 MiB", gzipped(t, paddedJSON(16*mib-1)), true, http.StatusOK},
		{"gzip, inflating to 16 MiB", gzipped(t, paddedJSON(16*mib)), true, http.StatusOK},
		{"gzip, inflating past 16 MiB", gzipped(t, paddedJSON(16*mib+1)), true, http.StatusRequestEntityTooLarge},
	} {
		for sent, length := range map[string]int64{"with its length": int64(len(tc.body)), "chunked": -1} {
			t.Run(tc.name+", "+sent, func(t *testing.T) {
				largeBodyPlaces(t, noLargePlaceWait)
				w := serveOTLP(h, otlpLogsRequestOf(bytes.NewReader(tc.body), length, tc.gz))
				if w.Code != tc.status {
					t.Errorf("status %d, want %d: %s", w.Code, tc.status, w.Body)
				}
			})
		}
	}
}

// With both places taken a body of 4 MiB, compressed or not, is served,
// and one byte more is answered 503 with Retry-After. A place that comes
// free within the wait is taken.
func TestOTLPLargeBodyWaitsForAPlace(t *testing.T) {
	h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, UnmappedDialect{}, nil)
	gate := largeBodyPlaces(t, noLargePlaceWait)
	for range otlpLargeBodyPlaces {
		if !gate.acquire(context.Background()) {
			t.Fatal("an empty gate gave no place")
		}
	}
	largest := paddedJSON(4 << 20)
	large := paddedJSON(4<<20 + 1)

	if w := serveOTLP(h, otlpLogsRequestOf(bytes.NewReader(largest), int64(len(largest)), false)); w.Code != http.StatusOK {
		t.Errorf("4 MiB: status %d", w.Code)
	}
	gz := gzipped(t, paddedJSON(maxOTLPDecompressedBytes))
	if w := serveOTLP(h, otlpLogsRequestOf(bytes.NewReader(gz), int64(len(gz)), true)); w.Code != http.StatusOK {
		t.Errorf("gzip inflating to 16 MiB: status %d", w.Code)
	}
	for _, length := range []int64{int64(len(large)), -1} {
		w := serveOTLP(h, otlpLogsRequestOf(bytes.NewReader(large), length, false))
		if w.Code != http.StatusServiceUnavailable {
			t.Fatalf("over 4 MiB: status %d", w.Code)
		}
		if got := w.Header().Get("Retry-After"); got != strconv.Itoa(otlpDecodeRetryAfterSeconds) {
			t.Errorf("Retry-After %q", got)
		}
		var status OTLPStatus
		if err := json.Unmarshal(w.Body.Bytes(), &status); err != nil {
			t.Fatal(err)
		}
		if want := (OTLPStatus{Code: grpcCodeUnavailable, Message: "receiver busy; retry the export"}); status != want {
			t.Errorf("body %+v, want %+v", status, want)
		}
	}

	gate.wait = largePlaceTestWait
	served := make(chan int)
	go func() {
		served <- serveOTLP(h, otlpLogsRequestOf(bytes.NewReader(large), int64(len(large)), false)).Code
	}()
	gate.release()
	if code := <-served; code != http.StatusOK {
		t.Errorf("after a place came free: status %d", code)
	}
	gate.release()
}

// Two large uploads that stall hold both places, and exports of up to
// 4 MiB are served all the same. One that declares a large body and has
// sent no more than 4 MiB of it holds none.
func TestOTLPSlowLargeUploadsDoNotHoldUpOthers(t *testing.T) {
	h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, UnmappedDialect{}, nil)
	gate := largeBodyPlaces(t, noLargePlaceWait)
	const size = maxOTLPPlainBytes
	body := paddedJSON(size)

	type upload struct {
		w    *io.PipeWriter
		code chan int
	}
	start := func(length int64) upload {
		r, w := io.Pipe()
		u := upload{w, make(chan int, 1)}
		go func() {
			code := serveOTLP(h, otlpLogsRequestOf(r, length, false)).Code
			// A body the receiver did not read to its end: the write below
			// then fails instead of waiting for a reader.
			_ = r.Close()
			u.code <- code
		}()
		return u
	}
	write := func(u upload, b []byte) {
		t.Helper()
		if _, err := u.w.Write(b); err != nil {
			t.Fatal(err)
		}
	}

	declared := start(size)
	write(declared, body[:otlpUngatedBodyBytes])
	if n := len(gate.slots); n != 0 {
		t.Errorf("a large body of which 4 MiB arrived holds %d place(s)", n)
	}

	// A pipe's write returns once the receiver has read it all, and it
	// reads the second byte past 4 MiB only with a place in hand.
	const sent = otlpUngatedBodyBytes + 2
	slow := []upload{start(size), start(-1)}
	for _, u := range slow {
		write(u, body[:sent])
	}
	if n := len(gate.slots); n != otlpLargeBodyPlaces {
		t.Fatalf("%d places taken, want %d", n, otlpLargeBodyPlaces)
	}
	if w := postOTLP(h, otlpMediaJSON, false, []byte("{}")); w.Code != http.StatusOK {
		t.Errorf("a small export beside two slow large ones: status %d", w.Code)
	}
	if w := postOTLP(h, otlpMediaJSON, false, body); w.Code != http.StatusServiceUnavailable {
		t.Errorf("a third large export: status %d", w.Code)
	}

	for _, u := range slow {
		write(u, body[sent:])
		_ = u.w.Close()
		if code := <-u.code; code != http.StatusOK {
			t.Errorf("a slow upload that finished: status %d", code)
		}
	}
	write(declared, body[otlpUngatedBodyBytes:])
	_ = declared.w.Close()
	if code := <-declared.code; code != http.StatusOK {
		t.Errorf("the upload that paused at 4 MiB: status %d", code)
	}
}

// placeCountingDialect records how many places are taken while it maps.
type placeCountingDialect struct {
	UnmappedDialect
	gate *otlpGate
	seen []int
}

func (d *placeCountingDialect) MapLogs(ctx context.Context, req *collogs.ExportLogsServiceRequest) OTLPMapping {
	d.seen = append(d.seen, len(d.gate.slots))
	return d.UnmappedDialect.MapLogs(ctx, req)
}

// A large body keeps its place until it is mapped, a small one has none,
// and however a request ends the place comes back (largeBodyPlaces checks
// it).
func TestOTLPLargeBodyPlaceIsHeldAndReleased(t *testing.T) {
	large := paddedJSON(otlpUngatedBodyBytes + 1)

	t.Run("held while mapping", func(t *testing.T) {
		d := &placeCountingDialect{gate: largeBodyPlaces(t, noLargePlaceWait)}
		h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, d, nil)
		postOTLP(h, otlpMediaJSON, false, large)
		postOTLP(h, otlpMediaJSON, false, []byte("{}"))
		if len(d.seen) != 2 || d.seen[0] != 1 || d.seen[1] != 0 {
			t.Errorf("places taken while mapping a large and a small body: %v, want [1 0]", d.seen)
		}
	})
	t.Run("a body that does not decode", func(t *testing.T) {
		largeBodyPlaces(t, noLargePlaceWait)
		h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, UnmappedDialect{}, nil)
		if w := postOTLP(h, otlpMediaJSON, false, bytes.Repeat([]byte("x"), len(large))); w.Code != http.StatusBadRequest {
			t.Errorf("status %d", w.Code)
		}
	})
	t.Run("a connection that breaks", func(t *testing.T) {
		largeBodyPlaces(t, noLargePlaceWait)
		h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, UnmappedDialect{}, nil)
		broken := io.MultiReader(bytes.NewReader(large), brokenReader{})
		if w := serveOTLP(h, otlpLogsRequestOf(broken, maxOTLPPlainBytes, false)); w.Code != http.StatusBadRequest {
			t.Errorf("status %d", w.Code)
		}
	})
	t.Run("no decode slot", func(t *testing.T) {
		largeBodyPlaces(t, noLargePlaceWait)
		saved := otlpDecodes
		otlpDecodes = newOTLPGate(0, noLargePlaceWait)
		defer func() { otlpDecodes = saved }()
		h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, UnmappedDialect{}, nil)
		if w := postOTLP(h, otlpMediaJSON, false, large); w.Code != http.StatusServiceUnavailable {
			t.Errorf("status %d", w.Code)
		}
	})
	t.Run("a panic", func(t *testing.T) {
		largeBodyPlaces(t, noLargePlaceWait)
		h := OTLPLogsHandler(allowAll{}, nopPublisher{}, nil, panicDialect{}, nil)
		defer func() {
			if recover() == nil {
				t.Error("the dialect's panic did not propagate")
			}
		}()
		postOTLP(h, otlpMediaJSON, false, large)
	})
}

type brokenReader struct{}

func (brokenReader) Read([]byte) (int, error) { return 0, errors.New("connection reset") }

// Reading the largest body allocates one buffer of its size beside what
// reading 4 MiB does, whether or not the client says how long it is.
func TestOTLPLargeBodyReadAllocatesOneBuffer(t *testing.T) {
	largeBodyPlaces(t, noLargePlaceWait)
	sent := make([]byte, maxOTLPPlainBytes)
	for i := range sent {
		sent[i] = byte(rand.IntN(256)) //nolint:gosec // test data
	}
	for _, length := range []int64{int64(len(sent)), -1} {
		var (
			body   otlpBody
			status int
		)
		req := otlpLogsRequestOf(bytes.NewReader(sent), length, false)
		got := allocated(func() { body, status, _ = readOTLPBody(req, false) })
		if status != 0 || !bytes.Equal(body.raw, sent) {
			t.Fatalf("status %d, %d bytes read as sent: %v", status, len(body.raw), bytes.Equal(body.raw, sent))
		}
		body.release()
		// The first 4 MiB are read into a buffer that doubles, 8 MiB in all.
		if limit := uint64(maxOTLPPlainBytes + 2*otlpUngatedBodyBytes + 1<<20); got > limit {
			t.Errorf("length %d: allocated %d bytes, want under %d", length, got, limit)
		}
	}
}

// A slot is sized for a gzip body; an uncompressed one, which is not
// inflated into a second buffer, must not need more.
func TestOTLPPlainBodyFitsADecodeSlot(t *testing.T) {
	if maxOTLPPlainBytes+maxOTLPDecodeHeapBytes > otlpDecodeWorstCaseBytes {
		t.Errorf("a plain body and its decode take %d bytes, a slot is sized for %d",
			maxOTLPPlainBytes+maxOTLPDecodeHeapBytes, otlpDecodeWorstCaseBytes)
	}
}
