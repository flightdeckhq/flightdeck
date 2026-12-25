package handlers

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net/http"
	"time"

	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/reflect/protoreflect"
)

// OTLP request size limits. maxOTLPCompressedBytes is a gzip body as
// sent: four times the 1 MiB /v1/events cap, since one export batches
// many records (512 per request by default in the OpenTelemetry SDKs),
// each possibly carrying prompt text. maxOTLPDecompressedBytes bounds
// the body after gzip: OTLP payloads compress several times over, so a
// 4 MiB gzip body may legitimately inflate past 4 MiB, and 16 MiB stops
// a decompression bomb long before it exhausts memory.
// maxOTLPPlainBytes is a body sent uncompressed. It is what a gzip body
// may inflate to, because it costs the same to decode and an exporter
// that cannot compress has no other way to send it: Gemini CLI neither
// compresses nor splits an export, and its model calls repeat the whole
// conversation, about 5 MB with one image in it. The edge proxy must
// allow maxOTLPPlainBytes on /ingest/.
const (
	maxOTLPCompressedBytes   = 4 << 20
	maxOTLPDecompressedBytes = 16 << 20
	maxOTLPPlainBytes        = maxOTLPDecompressedBytes
)

// Bodies past otlpUngatedBodyBytes. What every request may make the
// receiver buffer before it holds a decode slot is otlpUngatedBodyBytes,
// the gzip limit, so only uncompressed bodies go past it. Those take one
// of otlpLargeBodyPlaces, held until the body is decoded and mapped, so
// their buffers add at most otlpLargeBodyPlaces * maxOTLPPlainBytes,
// 32 MiB, whatever the number of connections. Two, so that one slow
// upload does not hold up every other large export; more would only queue
// for the decode slots. A request that finds no place within
// otlpDecodeSlotWait is answered as one that finds no slot is.
const (
	otlpUngatedBodyBytes = maxOTLPCompressedBytes
	otlpLargeBodyPlaces  = 2
)

// Decode cost. Decoding allocates far more than the body for some
// shapes: a protobuf message can be two bytes on the wire and a few
// hundred bytes in memory, so 16 MiB of empty messages would decode
// into gigabytes. Before decoding, the receiver estimates the heap the
// decode will take: the body (strings are copied out of it) plus a
// cost per message and per scalar element, the costs measured with
// runtime.MemStats over the OTLP message types and rounded up (the
// largest message, an empty Span, took 334 bytes from protobuf and 358
// from JSON; a JSON scalar took 74 bytes and a packed varint 9). A
// request whose estimate passes maxOTLPDecodeHeapBytes is refused with
// 413. 48 MiB admits any realistic export: a full 512-record batch of
// Claude Code log records, about 30 attributes each, estimates at about
// 20 MiB, and a 16 MiB body of prompt text at little over 16 MiB.
const (
	maxOTLPDecodeHeapBytes  = 48 << 20
	otlpHeapPerMessage      = 512
	otlpHeapPerJSONScalar   = 128
	otlpHeapPerPackedScalar = 16
)

// maxOTLPNestingDepth bounds how deeply a request may nest objects,
// arrays or messages; deeper is a 400. OTLP nests a log record or span
// seven levels below the request, and attribute values nest further
// only through kvlist and array values, which no exporter nests more
// than a few levels. 128 leaves ample room while keeping the walks
// that estimate the decode cost shallow and their stacks small.
const maxOTLPNestingDepth = 128

// Decode concurrency. Each request inflates, decodes and maps its body
// while holding one of otlpDecodeSlots, so what inflating, decoding and
// mapping hold in memory at once is bounded by otlpDecodeMemoryBudget
// whatever the traffic. A slot is sized for the worst request admitted:
// a gzip body as sent, inflated, and decoded at the estimate cap (an
// uncompressed body holds less). The body as sent is read before the slot
// is taken, so requests still being read or waiting for a slot are
// outside the budget: their first otlpUngatedBodyBytes are bounded only
// by the server's read timeout and the number of connections, as
// /v1/events bodies are, and the rest by the large-body places. Taking
// the slot before reading would let slow uploads hold every slot. The budget is half
// the Helm chart's default 512 MiB ingestion memory limit, leaving the
// rest for /v1/events and the runtime; it gives 3 slots, which is no
// constraint on throughput because decoding is CPU-bound and an
// ingestion pod runs on at most one CPU. A request that finds no slot
// free within otlpDecodeSlotWait is answered 503 with Retry-After
// otlpDecodeRetryAfterSeconds, which OTLP exporters honour.
const (
	otlpDecodeWorstCaseBytes    = maxOTLPCompressedBytes + maxOTLPDecompressedBytes + maxOTLPDecodeHeapBytes
	otlpDecodeMemoryBudget      = 256 << 20
	otlpDecodeSlots             = otlpDecodeMemoryBudget / otlpDecodeWorstCaseBytes
	otlpDecodeSlotWait          = 2 * time.Second
	otlpDecodeRetryAfterSeconds = 1
)

// otlpBusyMessage is the message of a 503 for want of a decode slot or a
// place for a large body.
const otlpBusyMessage = "receiver busy; retry the export"

// errOTLPDecodeTooLarge marks a request whose decode would pass
// maxOTLPDecodeHeapBytes (413).
var errOTLPDecodeTooLarge = errors.New("request decodes past the receiver's memory limit")

// otlpGate is a semaphore shared by the three OTLP routes, whose wait is
// bounded.
type otlpGate struct {
	slots chan struct{}
	wait  time.Duration
}

func newOTLPGate(slots int, wait time.Duration) *otlpGate {
	return &otlpGate{slots: make(chan struct{}, slots), wait: wait}
}

// otlpDecodes is the process-wide decode gate.
var otlpDecodes = newOTLPGate(otlpDecodeSlots, otlpDecodeSlotWait)

// otlpLargeBodies is the process-wide gate of bodies past
// otlpUngatedBodyBytes.
var otlpLargeBodies = newOTLPGate(otlpLargeBodyPlaces, otlpDecodeSlotWait)

// acquire takes a slot, waiting at most g.wait; it reports false when
// none came free or ctx ended first.
func (g *otlpGate) acquire(ctx context.Context) bool {
	select {
	case g.slots <- struct{}{}:
		return true
	default:
	}
	timer := time.NewTimer(g.wait)
	defer timer.Stop()
	select {
	case g.slots <- struct{}{}:
		return true
	case <-timer.C:
		return false
	case <-ctx.Done():
		return false
	}
}

func (g *otlpGate) release() { <-g.slots }

// readCapped appends r to buf until EOF, and reports over, returning the
// limit+1 bytes it has, once they are more than limit. A buffer that is
// too small grows by doubling, never past limit+1.
func readCapped(r io.Reader, buf []byte, limit int) (b []byte, over bool, err error) {
	for {
		if len(buf) == cap(buf) {
			if len(buf) > limit {
				return buf, true, nil
			}
			grown := make([]byte, len(buf), min(2*cap(buf), limit+1))
			copy(grown, buf)
			buf = grown
		}
		n, err := r.Read(buf[len(buf):cap(buf)])
		buf = buf[:len(buf)+n]
		if errors.Is(err, io.EOF) {
			return buf, len(buf) > limit, nil
		}
		if err != nil {
			return nil, false, err
		}
	}
}

// otlpInitialReadBytes sizes the first read buffer of a body sent
// without a Content-Length; it grows from there. Sizing it up front
// from the declared length instead would let a client that declares
// 4 MiB and sends nothing make the receiver allocate 4 MiB.
const otlpInitialReadBytes = 64 << 10

// otlpBody is a request body as sent. One past otlpUngatedBodyBytes
// holds a place of otlpLargeBodies until release.
type otlpBody struct {
	raw   []byte
	place *otlpGate
}

func (b otlpBody) release() {
	if b.place != nil {
		b.place.release()
	}
}

// readOTLPBody reads the request body as sent, within
// maxOTLPCompressedBytes when it is gzip and maxOTLPPlainBytes when it is
// not. It returns the body, which the caller releases, or a non-zero HTTP
// status and a message: 413 past the limit, 400 for a body that cannot be
// read, 503 when no place for a large body came free.
func readOTLPBody(r *http.Request, gzipped bool) (otlpBody, int, string) {
	limit, tooLarge := maxOTLPPlainBytes, "request body exceeds 16 MiB"
	if gzipped {
		limit, tooLarge = maxOTLPCompressedBytes, "gzip request body exceeds 4 MiB"
	}
	if r.ContentLength > int64(limit) {
		return otlpBody{}, http.StatusRequestEntityTooLarge, tooLarge
	}
	hint := otlpInitialReadBytes
	if r.ContentLength >= 0 {
		hint = min(int(r.ContentLength), otlpInitialReadBytes)
	}
	raw, over, err := readCapped(r.Body, make([]byte, 0, hint+1), otlpUngatedBodyBytes)
	if err != nil {
		return otlpBody{}, http.StatusBadRequest, "unable to read request body"
	}
	if !over {
		return otlpBody{raw: raw}, 0, ""
	}
	if limit <= otlpUngatedBodyBytes {
		return otlpBody{}, http.StatusRequestEntityTooLarge, tooLarge
	}

	gate := otlpLargeBodies
	if !gate.acquire(r.Context()) {
		return otlpBody{}, http.StatusServiceUnavailable, otlpBusyMessage
	}
	// One buffer for the whole body, so a place never costs more than
	// limit+1 bytes: growing by doubling would hold two at a time.
	size := limit
	if r.ContentLength > otlpUngatedBodyBytes {
		size = int(r.ContentLength)
	}
	raw, over, err = readCapped(r.Body, append(make([]byte, 0, size+1), raw...), limit)
	if err != nil || over {
		gate.release()
		if over {
			return otlpBody{}, http.StatusRequestEntityTooLarge, tooLarge
		}
		return otlpBody{}, http.StatusBadRequest, "unable to read request body"
	}
	return otlpBody{raw: raw, place: gate}, 0, ""
}

// gzipTrailerSizeBytes is the length of the ISIZE field that ends a
// gzip stream: the uncompressed size modulo 2^32, little-endian.
const gzipTrailerSizeBytes = 4

// inflateOTLPBody decompresses a gzip body into a buffer sized exactly
// from its ISIZE trailer, so inflating never copies or over-allocates.
// A stream whose trailer declares more than maxOTLPDecompressedBytes is
// refused with 413 before anything is inflated, and one that inflates
// to anything but what it declares is not valid gzip (400): inflating
// stops one byte past the declared size, so a false trailer cannot
// inflate past the limit. Exporters send one gzip member, whose
// trailer holds the whole size.
func inflateOTLPBody(raw []byte) ([]byte, int, string) {
	// The header is checked first, so a body that is not gzip at all
	// is a 400 whatever its last bytes say.
	zr, err := gzip.NewReader(bytes.NewReader(raw))
	if err != nil || len(raw) < gzipTrailerSizeBytes {
		return nil, http.StatusBadRequest, "request body is not valid gzip"
	}
	defer func() { _ = zr.Close() }()
	declared := binary.LittleEndian.Uint32(raw[len(raw)-gzipTrailerSizeBytes:])
	if declared > maxOTLPDecompressedBytes {
		return nil, http.StatusRequestEntityTooLarge, "request body exceeds 16 MiB decompressed"
	}
	body, over, err := readCapped(zr, make([]byte, 0, int(declared)+1), int(declared))
	if err != nil || over || len(body) != int(declared) {
		return nil, http.StatusBadRequest, "request body is not valid gzip"
	}
	return body, 0, ""
}

// decodeOTLPRequest decodes body into req in enc, first estimating the
// heap the decode takes. It returns 0, or 413 for a request whose
// estimate passes maxOTLPDecodeHeapBytes and 400 for one that does not
// decode. A JSON body is rewritten in place.
func decodeOTLPRequest(enc otlpEncoding, body []byte, req proto.Message) (int, string) {
	var err error
	if enc == otlpEncodingProtobuf {
		if _, err = estimateOTLPProtobuf(body, req.ProtoReflect().Descriptor()); err == nil {
			err = proto.Unmarshal(body, req)
		}
	} else {
		err = unmarshalOTLPJSON(body, req)
	}
	switch {
	case err == nil:
		return 0, ""
	case errors.Is(err, errOTLPDecodeTooLarge):
		return http.StatusRequestEntityTooLarge, errOTLPDecodeTooLarge.Error()
	default:
		return http.StatusBadRequest, ""
	}
}

// estimateOTLPProtobuf walks a protobuf body by its message descriptor,
// allocating nothing, and refuses one whose decode would pass
// maxOTLPDecodeHeapBytes or that nests deeper than
// maxOTLPNestingDepth. A body that is not valid protobuf wire format is
// an error too, caught here before decoding.
func estimateOTLPProtobuf(body []byte, md protoreflect.MessageDescriptor) (int64, error) {
	heap := int64(len(body))
	err := walkOTLPProtobuf(body, md, 0, &heap)
	return heap, err
}

func walkOTLPProtobuf(b []byte, md protoreflect.MessageDescriptor, depth int, heap *int64) error {
	if depth >= maxOTLPNestingDepth {
		return fmt.Errorf("protobuf nested deeper than %d", maxOTLPNestingDepth)
	}
	fields := md.Fields()
	for len(b) > 0 {
		num, typ, n := protowire.ConsumeTag(b)
		if n < 0 {
			return protowire.ParseError(n)
		}
		b = b[n:]
		fd := fields.ByNumber(num)
		if fd != nil && typ == protowire.BytesType {
			if fd.Kind() == protoreflect.MessageKind {
				v, m := protowire.ConsumeBytes(b)
				if m < 0 {
					return protowire.ParseError(m)
				}
				*heap += otlpHeapPerMessage
				if *heap > maxOTLPDecodeHeapBytes {
					return errOTLPDecodeTooLarge
				}
				if err := walkOTLPProtobuf(v, fd.Message(), depth+1, heap); err != nil {
					return err
				}
				b = b[m:]
				continue
			}
			if fd.IsList() && packedElemSize(fd.Kind()) >= 0 {
				v, m := protowire.ConsumeBytes(b)
				if m < 0 {
					return protowire.ParseError(m)
				}
				*heap += int64(packedElements(v, packedElemSize(fd.Kind()))) * otlpHeapPerPackedScalar
				if *heap > maxOTLPDecodeHeapBytes {
					return errOTLPDecodeTooLarge
				}
				b = b[m:]
				continue
			}
		}
		if fd != nil && fd.IsList() {
			// One element of an unpacked repeated field.
			*heap += otlpHeapPerPackedScalar
			if *heap > maxOTLPDecodeHeapBytes {
				return errOTLPDecodeTooLarge
			}
		}
		m := protowire.ConsumeFieldValue(num, typ, b)
		if m < 0 {
			return protowire.ParseError(m)
		}
		b = b[m:]
	}
	return nil
}

// packedElemSize is the wire size of one element of a packed repeated
// field of kind k: 0 for varints, 4 or 8 for fixed-size kinds, -1 for
// kinds that cannot be packed.
func packedElemSize(k protoreflect.Kind) int {
	switch k {
	case protoreflect.BoolKind, protoreflect.EnumKind,
		protoreflect.Int32Kind, protoreflect.Sint32Kind, protoreflect.Uint32Kind,
		protoreflect.Int64Kind, protoreflect.Sint64Kind, protoreflect.Uint64Kind:
		return 0
	case protoreflect.Fixed32Kind, protoreflect.Sfixed32Kind, protoreflect.FloatKind:
		return 4
	case protoreflect.Fixed64Kind, protoreflect.Sfixed64Kind, protoreflect.DoubleKind:
		return 8
	}
	return -1
}

// packedElements counts the elements of a packed field's payload: the
// bytes that end a varint, or the payload over the fixed size.
func packedElements(v []byte, size int) int {
	if size > 0 {
		return len(v) / size
	}
	n := 0
	for _, c := range v {
		if c < 0x80 {
			n++
		}
	}
	return n
}
