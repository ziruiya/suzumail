#!/usr/bin/env python3
"""SuzuMail attachment-total limit milter (streaming, bounded memory).

Enforces the frozen SuzuMail rule "sum of attachment payloads <= 25 MiB"
(SPEC v0.3 / p0-determinations-r2) at the DATA stage for the three
milter-covered entry points: SMTP inbound, SMTP submission and JMAP
submission. A message whose attachments' *decoded* bytes total more than
LIMIT bytes is rejected at end-of-DATA with 554 5.7.1.

Counting rule (aligned with the attachment list produced by Stalwart
JMAP and displayed by Bulwark; P1 batch-3 reconciliation):
  a MIME leaf part counts when Content-Disposition is "attachment", or
  it carries a filename/name, whatever its maintype -- a text/plain
  part with a filename is shown as an attachment by the client and
  therefore counts. Counted size is the transfer-decoded byte count
  (base64 / quoted-printable decoded; other encodings raw).
  A message/rfc822 part that is itself an attachment (disposition
  "attachment" or a filename present) counts ONCE, as one attachment,
  at its complete transfer-decoded size: the nested message's own
  attachments are part of those bytes and are NOT added a second time.
  A message/rfc822 part that is not itself an attachment is traversed,
  and its inner attachments count individually.

Streaming design: the message body is never buffered. A frame-stack MIME
parser consumes the milter body chunks incrementally:
  - boundary scanning keeps only a tail carry of len(boundary)+6 bytes in
    the pending buffer;
  - part headers are accumulated in a buffer capped at 64 KiB;
  - base64 is counted by symbol quanta (no decoded copy is materialised);
  - quoted-printable is counted by a length-only state machine.
Per-connection parser state is therefore bounded by roughly
64 KiB (current protocol chunk) + 64 KiB (part headers) + <1 KiB of
carries, independent of message size. See selftest.py for the
differential test against the stdlib-based prototype counting.

Failure semantics: FAIL-CLOSED (frozen contract for the three
milter-covered entry points). A confirmed over-limit total is rejected
with 554. Anything that prevents a complete, reliable measurement --
milter unreachable (deploy with tempFailOnError=true), an internal
error, or an incomplete parse (part-count / nesting-depth / header-size
caps exceeded, a multipart without a boundary, an unparseable header
block) -- is answered with a 451 temporary failure (the JMAP path
surfaces the corresponding temporary error). An incomplete measurement
is never treated as a compliant result. The ClamAV milter in the same
chain keeps its own fail-closed behaviour, unchanged.

Stdlib only. Configuration via environment:
  ATTACH_LIMIT_BYTES  default 26214400 (25 MiB)
  ATTACH_LIMIT_HOST   default 0.0.0.0
  ATTACH_LIMIT_PORT   default 7360
  ATTACH_LIMIT_LOG    optional file path; logs always go to stdout too
"""

import email
import email.parser
import email.policy
import json
import os
import socket
import struct
import threading
import time

LIMIT = int(os.environ.get("ATTACH_LIMIT_BYTES", "26214400"))
HOST = os.environ.get("ATTACH_LIMIT_HOST", "0.0.0.0")
PORT = int(os.environ.get("ATTACH_LIMIT_PORT", "7360"))
LOG_PATH = os.environ.get("ATTACH_LIMIT_LOG", "")

MAX_HEADER_BYTES = 65536          # per-part header block cap
MAX_PARTS = 10000                 # measurement incomplete beyond this
MAX_DEPTH = 25                    # MIME nesting depth cap (same)

_log_lock = threading.Lock()
_log_file = open(LOG_PATH, "a", buffering=1) if LOG_PATH else None


def logj(obj):
    line = json.dumps(obj, ensure_ascii=False)
    with _log_lock:
        print(line, flush=True)
        if _log_file:
            _log_file.write(line + "\n")


# ---------------------------------------------------------------------------
# Transfer-decoded length counters (streaming, no payload materialisation)
# ---------------------------------------------------------------------------

_B64_DELETE = bytes(b for b in range(256)
                    if b not in b"ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                                b"abcdefghijklmnopqrstuvwxyz0123456789+/=")


class Base64Counter:
    """Counts decoded bytes of a base64 stream by 4-symbol quanta."""

    def __init__(self):
        self.total = 0
        self._carry = bytearray()

    def feed(self, data):
        cleaned = data.translate(None, _B64_DELETE)
        if not cleaned:
            return
        self._carry += cleaned
        n = len(self._carry) // 4 * 4
        if n:
            quanta = bytes(self._carry[:n])
            self.total += (n // 4) * 3 - quanta.count(b"=")
            del self._carry[:n]

    def finish(self):
        rem = bytes(self._carry)
        if len(rem) >= 2:
            self.total += len(rem) - rem.count(b"=") - 1
        self._carry.clear()
        return self.total


_HEX = frozenset(b"0123456789abcdefABCDEF")


class QuotedPrintableCounter:
    """Counts decoded bytes of a quoted-printable stream (quopri rules:
    trailing WSP before a line break is stripped, soft breaks vanish,
    line breaks themselves are preserved as bytes)."""

    _NORMAL, _EQ, _EQ_CR, _EQ_HEX1 = range(4)

    def __init__(self):
        self.total = 0
        self._state = self._NORMAL
        self._wsp = 0               # pending whitespace run length

    def _normal(self, c):
        if c == 0x3D:               # '='
            self._state = self._EQ
        elif c in (0x20, 0x09):     # WSP: hold until we know what follows
            self._wsp += 1
        elif c in (0x0D, 0x0A):     # line break: WSP before it is stripped
            self._wsp = 0
            self.total += 1
        else:
            self.total += self._wsp + 1
            self._wsp = 0

    def feed(self, data):
        for c in data:
            st = self._state
            if st == self._NORMAL:
                self._normal(c)
            elif st == self._EQ:
                if c == 0x0A:                   # soft break "=\n"
                    self._wsp = 0
                    self._state = self._NORMAL
                elif c == 0x0D:                 # maybe soft break "=\r\n"
                    self._state = self._EQ_CR
                elif c in _HEX:
                    self._state = self._EQ_HEX1
                else:                           # literal '='
                    self.total += self._wsp + 1
                    self._wsp = 0
                    self._state = self._NORMAL
                    self._normal(c)
            elif st == self._EQ_CR:
                if c == 0x0A:                   # soft break "=\r\n"
                    self._wsp = 0
                    self._state = self._NORMAL
                else:                           # "=\r" was literal '=' + CR
                    self.total += self._wsp + 1 + 1
                    self._wsp = 0
                    self._state = self._NORMAL
                    self._normal(c)
            else:  # _EQ_HEX1
                if c in _HEX:                   # complete escape: 1 byte
                    self.total += self._wsp + 1
                    self._wsp = 0
                    self._state = self._NORMAL
                else:                           # literal '=' + literal hex char
                    self.total += self._wsp + 2
                    self._wsp = 0
                    self._state = self._NORMAL
                    self._normal(c)

    def finish(self):
        if self._state == self._EQ:
            self.total += self._wsp + 1
        elif self._state == self._EQ_CR:
            self.total += self._wsp + 2
        elif self._state == self._EQ_HEX1:
            self.total += self._wsp + 2
        else:
            self.total += self._wsp
        self._wsp = 0
        self._state = self._NORMAL
        return self.total


class RawCounter:
    def __init__(self):
        self.total = 0

    def feed(self, data):
        self.total += len(data)

    def finish(self):
        return self.total


class DiscardSink:
    def feed(self, data):
        pass

    def finish(self):
        return 0


DISCARD = DiscardSink()


def make_sink(headers):
    """Decide, from a leaf part's headers, whether/how its decoded bytes
    count toward the attachment total. Client-aligned rule (batch-3):
    count when disposition == attachment, or a filename/name is present
    on any maintype -- including text/plain, which JMAP/Bulwark list as
    an attachment when it carries a filename."""
    disp = headers.get_content_disposition()
    fname = headers.get_filename()
    if disp != "attachment" and fname is None:
        return DISCARD
    cte = (headers.get("Content-Transfer-Encoding") or "").strip().lower()
    if cte == "base64":
        return Base64Counter()
    if cte == "quoted-printable":
        return QuotedPrintableCounter()
    return RawCounter()


# ---------------------------------------------------------------------------
# Streaming MIME parser (frame stack over a shared pending buffer)
# ---------------------------------------------------------------------------

def parse_header_block(block):
    """Parse a (small) header block with stdlib semantics."""
    if not block.endswith(b"\r\n"):
        block += b"\r\n"
    return email.parser.BytesParser(
        policy=email.policy.default).parsebytes(block, headersonly=True)


class Degraded(Exception):
    pass


class Frame:
    def step(self, p):
        return False

    def finish(self, p):
        pass


class HeadersFrame(Frame):
    """Accumulates one header block from the stream, then dispatches."""

    _TERMS = (b"\r\n\r\n", b"\n\n", b"\r\n\n", b"\n\r\n")

    def __init__(self, on_done, skip_eol=False):
        self.buf = bytearray()
        self.on_done = on_done
        # Part headers follow a boundary delimiter line whose line
        # terminator is left in the stream: skip exactly one EOL first.
        self._skip_eol = skip_eol

    def step(self, p):
        if self._skip_eol:
            # Consume exactly one delimiter-line EOL directly from the
            # pending buffer (never via offsets: header consumption is
            # computed against these buffers below).
            if p.buf.startswith(b"\r\n"):
                del p.buf[:2]
                self._skip_eol = False
            elif p.buf.startswith(b"\n"):
                del p.buf[:1]
                self._skip_eol = False
            elif bytes(p.buf) == b"\r":
                return False  # possible split CRLF: wait for more bytes
            elif p.buf:
                self._skip_eol = False
        had = len(p.buf)
        data = bytes(self.buf) + bytes(p.buf)
        end, term_len = -1, 0
        for term in self._TERMS:
            i = data.find(term)
            if i != -1 and (end == -1 or i < end):
                end, term_len = i, len(term)
        if end == -1:
            if len(data) > MAX_HEADER_BYTES:
                raise Degraded("header block exceeds cap")
            self.buf = bytearray(data)
            p.buf.clear()
            return had > 0
        if end > MAX_HEADER_BYTES:
            raise Degraded("header block exceeds cap")
        block = data[:end]
        consumed = end + term_len - len(self.buf)
        del p.buf[:consumed]
        self.buf.clear()
        headers = parse_header_block(block)
        p.stack.pop()
        self.on_done(p, headers)
        return True

    def finish(self, p):
        if self in p.stack:
            p.stack.remove(self)
        if self.buf:
            try:
                headers = parse_header_block(bytes(self.buf))
            except Exception:
                # An unparseable header block means the measurement
                # cannot be completed reliably: fail closed, never
                # substitute invented headers and carry on counting.
                p.degraded = True
                self.buf.clear()
                return
            self.buf.clear()
            self.on_done(p, headers)


class LeafFrame(Frame):
    """Streams one leaf part body to its sink until the enclosing
    multipart boundary (or end of stream when boundary is None).

    A delimiter is (CRLF|LF) "--" boundary ["--"] WSP*. The delimiter's
    leading line break is part of the delimiter (never counted); the
    delimiter line's own trailing line break is left in the stream,
    where it serves as the leading line break of the next delimiter."""

    def __init__(self, boundary, sink, on_end):
        self.needles = [] if boundary is None else \
            [b"\r\n--" + boundary, b"\n--" + boundary]
        self.sink = sink
        self.on_end = on_end  # callable(p, kind), kind in {"part","close"}
        self._counted = False

    def _count(self, p):
        if not self._counted:
            self._counted = True
            p.sum += self.sink.finish()

    def _find(self, buf):
        """Earliest delimiter candidate: (idx, needle_len) or (-1, 0)."""
        best, blen = -1, 0
        for ndl in self.needles:
            i = buf.find(ndl)
            if i != -1 and (best == -1 or i < best):
                best, blen = i, len(ndl)
        return best, blen

    def step(self, p):
        if not self.needles:
            if p.buf:
                self.sink.feed(bytes(p.buf))
                p.buf.clear()
                return True
            return False
        buf = p.buf
        idx, nlen = self._find(buf)
        if idx == -1:
            keep = len(self.needles[0]) + 2
            if len(buf) > keep:
                self.sink.feed(bytes(buf[:len(buf) - keep]))
                del buf[:len(buf) - keep]
                return True
            return False
        after = idx + nlen
        # If the bytes after the boundary token are too few to rule on
        # the delimiter line, wait for more (never guess on a split
        # delimiter: a wrong guess feeds boundary bytes into the count).
        avail = bytes(buf[after:after + 4])
        if len(avail) < 4 and all(c in b"-\t \r" for c in avail):
            return False
        j = after
        closing = False
        if buf[j:j + 2] == b"--":
            closing = True
            j += 2
        while j < len(buf) and buf[j] in (0x20, 0x09):
            j += 1
        if j >= len(buf):
            return False
        if buf[j] == 0x0D and j + 1 >= len(buf):
            return False  # CRLF split across chunks: wait
        if buf[j] == 0x0D and buf[j + 1] != 0x0A:
            valid = False
        elif buf[j] in (0x0D, 0x0A):
            valid = True
        else:
            valid = False
        if not valid:
            # Not a real delimiter: the needle bytes are content.
            self.sink.feed(bytes(buf[:after]))
            del buf[:after]
            return True
        if idx:
            self.sink.feed(bytes(buf[:idx]))
        del buf[:j]  # leave the delimiter line's EOL in the stream
        kind = "close" if closing else "part"
        p.stack.pop()
        self._count(p)
        self.on_end(p, kind)
        return True

    def finish(self, p):
        if self.needles:
            idx, _nlen = self._find(p.buf)
            data = bytes(p.buf[:idx]) if idx != -1 else bytes(p.buf)
        else:
            data = bytes(p.buf)
        if data:
            self.sink.feed(data)
        p.buf.clear()
        if self in p.stack:
            p.stack.remove(self)
        self._count(p)


class MultipartFrame(Frame):
    """A multipart body. Its parts are consumed by child frames; this
    frame only reacts when a part (or the preamble) ends."""

    def __init__(self, boundary, on_close):
        self.boundary = boundary
        self.on_close = on_close  # callable(p) or None for root

    def begin(self, p):
        # The first delimiter of a multipart body may sit at the very
        # start of the body (no preceding CRLF). Inject a virtual CRLF
        # so the needle (which includes the delimiter's CRLF) matches.
        p.buf[:0] = b"\r\n"
        p.push(LeafFrame(self.boundary, DISCARD, self._preamble_end))

    def _preamble_end(self, p, kind):
        if kind == "close":
            self._closed(p)
        else:
            p.push(HeadersFrame(self._part_headers, skip_eol=True))

    def _part_headers(self, p, headers):
        p.part_count += 1
        if p.part_count > MAX_PARTS or len(p.stack) > MAX_DEPTH:
            raise Degraded("part count / depth cap")
        dispatch_body(p, headers, self.boundary, self._part_ended)

    def _part_ended(self, p, kind):
        if kind == "close":
            self._closed(p)
        else:
            p.push(HeadersFrame(self._part_headers, skip_eol=True))

    def _closed(self, p):
        if self in p.stack:
            p.stack.remove(self)
        if self.on_close is not None:
            self.on_close(p)

    def finish(self, p):
        if self in p.stack:
            p.stack.remove(self)


def dispatch_body(p, headers, enclosing_boundary, on_end):
    """Push the frame(s) that consume one body whose headers are known.
    enclosing_boundary terminates this body (None = end of stream)."""
    ctype = headers.get_content_type()
    if ctype.startswith("multipart/"):
        boundary = headers.get_param("boundary", header="content-type")
        if boundary:
            bnd = boundary.encode("utf-8", "surrogateescape") \
                if isinstance(boundary, str) else boundary

            def after_close(pp, _b=enclosing_boundary, _e=on_end):
                # Inner multipart closed; the rest of this part (up to
                # the enclosing boundary) is epilogue: discard it.
                pp.push(LeafFrame(_b, DISCARD, _e))

            mp = MultipartFrame(bnd, after_close)
            p.push(mp)
            mp.begin(p)
            return
        # Multipart without a boundary parameter: its parts cannot be
        # parsed at all, so no reliable measurement exists -> degraded
        # (fail-closed at decision time), never an opaque pass-through.
        raise Degraded("multipart without boundary parameter")
    if ctype == "message/rfc822":
        if (headers.get_content_disposition() == "attachment"
                or headers.get_filename() is not None):
            # The nested message is itself one attachment (this is how
            # JMAP/Bulwark present it: one entry, size = the complete
            # nested message). Count its full transfer-decoded payload
            # once; do not traverse it, so its inner attachments --
            # already inside those bytes -- are not counted twice.
            p.push(LeafFrame(enclosing_boundary, make_sink(headers),
                             on_end))
            return
        # Not itself an attachment: traverse the nested message and
        # count its inner attachments individually.
        def inner_done(pp, inner_headers):
            dispatch_body(pp, inner_headers, enclosing_boundary, on_end)
        p.push(HeadersFrame(inner_done))
        return
    p.push(LeafFrame(enclosing_boundary, make_sink(headers), on_end))


class StreamingAttachmentCounter:
    """Feed root headers (from milter L packets) and body chunks;
    finish() returns the total decoded attachment bytes."""

    def __init__(self):
        self.buf = bytearray()
        self.stack = []
        self.part_count = 0
        self.sum = 0
        self.degraded = False
        self._root_headers = []

    def push(self, frame):
        self.stack.append(frame)

    def feed_header(self, name, value):
        self._root_headers.append((name, value))

    def begin_body(self):
        block = b"".join(n + b": " + v + b"\r\n"
                         for n, v in self._root_headers) + b"\r\n"
        headers = parse_header_block(block)
        self.part_count = 1
        dispatch_body(self, headers, None, lambda p, k: None)

    def feed_body(self, chunk):
        if self.degraded:
            return
        self.buf += chunk
        try:
            while self.stack and self.stack[-1].step(self):
                pass
        except Degraded:
            self.degraded = True
            self.buf.clear()
        except Exception:
            self.degraded = True
            self.buf.clear()
            raise

    def finish(self):
        guard = 0
        while self.stack and guard < 10000:
            guard += 1
            self.stack[-1].finish(self)
        return self.sum


# ---------------------------------------------------------------------------
# Milter protocol server
# ---------------------------------------------------------------------------

def recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("eof")
        buf += chunk
    return buf


def send_packet(conn, cmd, data=b""):
    payload = cmd + data
    conn.sendall(struct.pack(">I", len(payload)) + payload)


class MilterConn:
    def __init__(self, conn):
        self.c = conn
        self.packets = 0
        self.reset()

    def reset(self):
        self.counter = StreamingAttachmentCounter()
        self.begun = False
        self.t_first_body = None
        self.error = None

    def handle(self):
        while True:
            hdr = recv_exact(self.c, 4)
            (ln,) = struct.unpack(">I", hdr)
            if ln <= 0 or ln > 1 << 26:
                return
            payload = recv_exact(self.c, ln)
            self.packets += 1
            cmd, data = payload[:1], payload[1:]
            if cmd == b"O":      # OPTNEG
                send_packet(self.c, b"O", struct.pack(">III", 2, 0, 0))
            elif cmd == b"D":    # MACRO: no reply
                pass
            elif cmd == b"A":    # ABORT
                self.reset()
            elif cmd == b"Q":    # QUIT
                return
            elif cmd == b"L":    # HEADER name\0value\0
                parts = data.split(b"\x00")
                if len(parts) >= 2:
                    self.counter.feed_header(parts[0], parts[1])
                send_packet(self.c, b"c")
            elif cmd == b"N":    # EOH -> body begins
                if not self.begun:
                    self.begun = True
                    try:
                        self.counter.begin_body()
                    except Exception as e:
                        self.counter.degraded = True
                        self.error = f"begin_body: {type(e).__name__}: {e}"
                send_packet(self.c, b"c")
            elif cmd == b"B":    # BODY chunk
                if self.t_first_body is None:
                    self.t_first_body = time.perf_counter()
                if not self.begun:   # no EOH seen: begin with headers so far
                    self.begun = True
                    try:
                        self.counter.begin_body()
                    except Exception:
                        self.counter.degraded = True
                try:
                    self.counter.feed_body(data)
                except Exception as e:
                    self.error = f"feed_body: {type(e).__name__}: {e}"
                send_packet(self.c, b"c")
            elif cmd == b"E":    # BODYEOB -> decide
                self.decide()
            elif cmd in (b"C", b"H", b"M", b"R", b"T", b"U"):
                send_packet(self.c, b"c")
            else:
                send_packet(self.c, b"c")

    def decide(self):
        t0 = time.perf_counter()
        total, degraded = 0, self.counter.degraded
        try:
            total = self.counter.finish()
        except Exception as e:
            degraded = True
            self.error = f"finish: {type(e).__name__}: {e}"
        incomplete = degraded or bool(self.error)
        over = (not incomplete) and total > LIMIT
        parse_ms = round((time.perf_counter() - t0) * 1000, 1)
        data_phase = round(time.perf_counter() - self.t_first_body, 3) \
            if self.t_first_body else None
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "total_attachment_bytes": total, "threshold": LIMIT,
               "decision": "REJECT" if over else
                           "TEMPFAIL" if incomplete else "ACCEPT",
               "degraded": degraded, "parse_ms": parse_ms,
               "data_phase_s": data_phase}
        if self.error:
            rec["error"] = self.error
        if incomplete:
            rec["level"] = "ALERT"
            rec["note"] = ("fail-closed: measurement incomplete, "
                           "message temporarily rejected")
        logj(rec)
        if incomplete:
            send_packet(self.c, b"y",
                        b"451 4.3.2 Attachment limit check temporarily "
                        b"unavailable\x00")
        elif over:
            send_packet(self.c, b"y",
                        b"554 5.7.1 Attachment total exceeds 25MiB limit\x00")
        else:
            send_packet(self.c, b"a")
        self.reset()


def serve():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, PORT))
    srv.listen(64)
    logj({"event": "listening", "addr": f"{HOST}:{PORT}", "threshold": LIMIT,
          "impl": "streaming"})
    while True:
        conn, _addr = srv.accept()
        conn.settimeout(600)

        def run(c=conn):
            handler = MilterConn(c)
            try:
                handler.handle()
            except Exception as e:
                # A connection that closes before its first packet is a
                # health-check probe, not an incident: stay silent so
                # the ALERT channel keeps its meaning.
                if handler.packets > 0:
                    logj({"level": "ALERT", "event": "conn_error",
                          "err": f"{type(e).__name__}: {e}"})
            finally:
                try:
                    c.close()
                except Exception:
                    pass

        threading.Thread(target=run, daemon=True).start()


if __name__ == "__main__":
    serve()
