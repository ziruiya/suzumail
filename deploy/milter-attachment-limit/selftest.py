#!/usr/bin/env python3
"""Differential self-test for attach_limit_milter.py.

Feeds a corpus of generated messages through the streaming counter the
same way the milter server does (headers one by one, body in chunks of
several sizes) and compares the total against the reference counting of
the P0 batch-8 prototype (stdlib email walk + get_payload(decode=True)).

Run: python3 selftest.py   (exit code 0 = all cases match)
"""

import base64
import email
import email.policy
import os
import quopri
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from attach_limit_milter import StreamingAttachmentCounter, LIMIT


def reference_total(raw):
    """Reference counting, batch-3 client-aligned semantics:
    - leaf counts when disposition == attachment or a filename/name is
      present (any maintype, text included);
    - a message/rfc822 part that is itself an attachment counts once
      at its full nested-message size -- not derivable from the parsed
      tree, so such cases supply an explicit expected total instead;
    - a message/rfc822 part that is not an attachment is traversed."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)

    def rec(part):
        if part.get_content_type() == "message/rfc822":
            if (part.get_content_disposition() == "attachment"
                    or part.get_filename() is not None):
                raise ValueError("rfc822-as-attachment needs explicit "
                                 "expected total")
            sub = part.get_payload(0)
            return rec(sub) if sub is not None else 0
        if part.is_multipart():
            return sum(rec(p) for p in part.get_payload())
        disp = part.get_content_disposition()
        fname = part.get_filename()
        if disp == "attachment" or fname is not None:
            payload = part.get_payload(decode=True) or b""
            return len(payload)
        return 0

    return rec(msg)


def streaming_total(raw, chunk_size):
    # Split headers/body like the milter feed path does.
    sep = raw.find(b"\r\n\r\n")
    head, body = raw[:sep], raw[sep + 4:]
    # Unfold header lines (the MTA delivers them unfolded).
    lines = []
    for line in head.split(b"\r\n"):
        if line[:1] in (b" ", b"\t") and lines:
            lines[-1] += b" " + line.strip()
        else:
            lines.append(line)
    counter = StreamingAttachmentCounter()
    for line in lines:
        if b":" in line:
            name, value = line.split(b":", 1)
            counter.feed_header(name.strip(), value.strip())
    # Mirror the milter server path: a Degraded raised while dispatching
    # or feeding is a degraded (fail-closed) outcome, not a crash.
    from attach_limit_milter import Degraded
    try:
        counter.begin_body()
        if chunk_size is None:
            counter.feed_body(body)
        else:
            for i in range(0, len(body), chunk_size):
                counter.feed_body(body[i:i + chunk_size])
    except Degraded:
        return counter.sum, True
    try:
        return counter.finish(), counter.degraded
    except Degraded:
        return counter.sum, True


def b64(data):
    return base64.encodebytes(data).replace(b"\n", b"\r\n")


def mixed(boundary, parts):
    out = (f"Content-Type: multipart/mixed; boundary=\"{boundary}\"\r\n"
           f"\r\npreamble ignored\r\n").encode()
    for headers, body in parts:
        out += f"--{boundary}\r\n".encode() + headers + b"\r\n" + body
        if not body.endswith(b"\r\n"):
            out += b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out


def att_headers(name, cte, disp=True, ctype="application/octet-stream"):
    h = f"Content-Type: {ctype}; name=\"{name}\"\r\n".encode()
    if cte:
        h += f"Content-Transfer-Encoding: {cte}\r\n".encode()
    if disp:
        h += f"Content-Disposition: attachment; filename=\"{name}\"\r\n".encode()
    return h


TEXT = (b"Content-Type: text/plain; charset=us-ascii\r\n", b"hello world\r\n")

CASES = {}


def case(name):
    def deco(fn):
        CASES[name] = fn()
        return fn
    return deco


rng = random.Random(20261201)


@case("plain_text")
def _():
    return (b"From: a@x\r\nTo: b@y\r\nSubject: t\r\n"
            b"Content-Type: text/plain; charset=us-ascii\r\n\r\nhello\r\n")


@case("one_b64_small")
def _():
    body = mixed("B1", [TEXT, (att_headers("a.bin", "base64"), b64(b"x" * 1000))])
    return b"From: a@x\r\n" + body


@case("exact_limit_two_parts")
def _():
    half = 13107200
    body = mixed("B2", [(att_headers("a.bin", "base64"), b64(os.urandom(half))),
                        (att_headers("b.bin", "base64"), b64(os.urandom(half)))])
    return b"From: a@x\r\n" + body


@case("limit_plus_one")
def _():
    body = mixed("B3", [(att_headers("a.bin", "base64"),
                         b64(os.urandom(26214401)))])
    return b"From: a@x\r\n" + body


@case("binary_attachments_fake_boundary")
def _():
    payload = os.urandom(5000) + b"\r\n--B4X\r\n" + os.urandom(5000) \
        + b"\r\n--B4 junk\r\n" + os.urandom(3000)
    assert b"\r\n--B4\r\n" not in payload and b"\r\n--B4--" not in payload
    body = mixed("B4", [TEXT, (att_headers("raw.bin", "binary"), payload)])
    return b"From: a@x\r\n" + body


@case("qp_attachment")
def _():
    raw = bytes(rng.randrange(256) for _ in range(5000))
    enc = quopri.encodestring(raw).replace(b"\n", b"\r\n")
    body = mixed("B5", [(att_headers("q.bin", "quoted-printable"), enc)])
    return b"From: a@x\r\n" + body


@case("nested_multipart")
def _():
    alt = (b"Content-Type: multipart/alternative; boundary=\"IN1\"\r\n",
           b"--IN1\r\nContent-Type: text/plain\r\n\r\nplain\r\n"
           b"--IN1\r\nContent-Type: text/html\r\n\r\n<b>html</b>\r\n"
           b"--IN1--\r\n")
    body = mixed("B6", [alt, (att_headers("n.bin", "base64"),
                              b64(os.urandom(777)))])
    return b"From: a@x\r\n" + body


@case("rfc822_with_inner_attachment")
def _():
    inner = mixed("IN2", [(att_headers("inner.bin", "base64"),
                           b64(os.urandom(4242)))])
    inner = b"From: c@z\r\nSubject: inner\r\n" + inner
    part = (b"Content-Type: message/rfc822\r\n"
            b"Content-Disposition: attachment; filename=\"fwd.eml\"\r\n", inner)
    body = mixed("B7", [TEXT, part])
    # Batch-3 semantics: the .eml is ONE attachment at its complete
    # size; the inner attachment is inside those bytes and must not
    # be added again (4242 would be double counting). The expected
    # size is the inner message as delimited on the wire: the CRLF
    # immediately preceding the outer boundary delimiter belongs to
    # the delimiter, not to the part body (inner ends with CRLF, and
    # mixed() adds no extra one), hence len(inner) - 2. This matches
    # the size JMAP reports for an .eml attachment.
    return (b"From: a@x\r\n" + body, len(inner) - 2)


@case("rfc822_not_attachment_inner_counted")
def _():
    inner = mixed("IN3", [(att_headers("inner2.bin", "base64"),
                           b64(os.urandom(3333)))])
    inner = b"From: c@z\r\nSubject: inner\r\n" + inner
    part = (b"Content-Type: message/rfc822\r\n", inner)
    body = mixed("B10", [TEXT, part])
    return b"From: a@x\r\n" + body


@case("text_filename_inline_counted")
def _():
    # text/plain, disposition inline, with filename: JMAP/Bulwark list
    # it as an attachment -> counts (batch-3 reconciliation).
    part = (b"Content-Type: text/plain; name=\"note.txt\"\r\n"
            b"Content-Disposition: inline; filename=\"note.txt\"\r\n",
            b"T" * 2345 + b"\r\n")
    return b"From: a@x\r\n" + mixed("B11", [TEXT, part])


@case("filename_rules")
def _():
    parts = [
        # text/plain with filename: counted (batch-3 client alignment:
        # JMAP/Bulwark list named text parts as attachments)
        (b"Content-Type: text/plain; name=\"note.txt\"\r\n", b"a" * 100),
        # application/pdf with name only: counted
        (b"Content-Type: application/pdf; name=\"doc.pdf\"\r\n"
         b"Content-Transfer-Encoding: base64\r\n", b64(b"p" * 200)),
        # disposition attachment, no filename, text/plain: counted
        (b"Content-Type: text/plain\r\nContent-Disposition: attachment\r\n"
         b"Content-Transfer-Encoding: base64\r\n", b64(b"q" * 300)),
    ]
    return b"From: a@x\r\n" + mixed("B8", parts)


@case("root_single_attachment")
def _():
    return (b"From: a@x\r\nContent-Type: application/octet-stream\r\n"
            b"Content-Transfer-Encoding: base64\r\n"
            b"Content-Disposition: attachment; filename=\"root.bin\"\r\n\r\n"
            + b64(os.urandom(999)))


@case("missing_closing_boundary")
def _():
    body = (b"Content-Type: multipart/mixed; boundary=\"B9\"\r\n\r\n"
            b"--B9\r\n" + att_headers("m.bin", "base64") + b"\r\n"
            + b64(os.urandom(1234)))
    return b"From: a@x\r\n" + body


# --- Incomplete-measurement cases: the counter must flag degraded ---
# (the milter then answers 451 fail-closed; totals are meaningless).

def _many_parts():
    out = b"Content-Type: multipart/mixed; boundary=\"MP\"\r\n\r\n"
    for _i in range(10001):
        out += b"--MP\r\nContent-Type: text/plain\r\n\r\nx\r\n"
    return out + b"--MP--\r\n"


def _deep_nesting():
    payload = (b"Content-Type: text/plain\r\n\r\ndeep\r\n")
    for i in range(30):
        bnd = f"DP{i}"
        payload = (f"Content-Type: multipart/mixed; boundary=\"{bnd}\"\r\n"
                   f"\r\n--{bnd}\r\n").encode() + payload \
            + f"\r\n--{bnd}--\r\n".encode()
    return b"From: a@x\r\n" + payload


def _oversized_header():
    part = (b"Content-Type: application/octet-stream\r\n"
            b"X-Pad: " + b"a" * 70000 + b"\r\n"
            b"Content-Disposition: attachment; filename=\"h.bin\"\r\n",
            b"z" * 10)
    return b"From: a@x\r\n" + mixed("B12", [TEXT, part])


def _multipart_no_boundary():
    return (b"From: a@x\r\nContent-Type: multipart/mixed\r\n\r\n"
            b"this multipart declares no boundary at all\r\n")


DEGRADED_CASES = {
    "incomplete_too_many_parts": (_many_parts(), (4096, None)),
    "incomplete_too_deep": (_deep_nesting(), (7, 4096, None)),
    "incomplete_oversized_header": (_oversized_header(), (4096, None)),
    "incomplete_no_boundary": (_multipart_no_boundary(), (7, 4096, None)),
}


def main():
    failures = 0
    for name, raw0 in CASES.items():
        if isinstance(raw0, tuple):
            raw, ref = raw0
        else:
            raw, ref = raw0, reference_total(raw0)
        for chunk in (1, 7, 4096, 65536, None):
            got, degraded = streaming_total(raw, chunk)
            ok = (got == ref and not degraded)
            if not ok:
                failures += 1
            print(f"{name:34s} chunk={str(chunk):6s} ref={ref:>9d} "
                  f"got={got:>9d} degraded={degraded} "
                  f"{'OK' if ok else 'MISMATCH'}")
    for name, (raw, chunks) in DEGRADED_CASES.items():
        for chunk in chunks:
            got, degraded = streaming_total(raw, chunk)
            ok = degraded
            if not ok:
                failures += 1
            print(f"{name:34s} chunk={str(chunk):6s} ref={'DEGRADED':>9s} "
                  f"got={got:>9d} degraded={degraded} "
                  f"{'OK' if ok else 'MISMATCH'}")
    print(f"\nlimit constant: {LIMIT}")
    print("RESULT:", "ALL OK" if failures == 0 else f"{failures} MISMATCHES")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
