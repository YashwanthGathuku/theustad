#!/usr/bin/env python3
"""Independently verify a TheUstad audit chain. Recomputes every hash.

This oracle deliberately shares no code with ``theustadlib.chain`` so that a
record TheUstad accepts is checked twice, by two independent implementations.
It must therefore apply exactly the same rules: sequence numbers, prev-links,
hashes, and UTF-8 bytes.

With ``--public-key FILE`` it also checks the Ed25519 signature in the
``<log>.sig`` sidecar, again with its own code (affine Edwards arithmetic,
not the library's extended coordinates).  It refuses a log with no
signature, a head signed by any other key, and a log whose last record is
not the signed head, which is how records cut off the end, or a log
rewritten from scratch, are caught.  Without a public key the hash chain
alone is checked and the result is reported as UNSIGNED.  Only the public
key is needed; nothing beyond the Python standard library is imported.

    python3 verify_chain.py LOG [--public-key FILE]
"""
import hashlib
import json
import os
import sys


# Ed25519 verification, RFC 8032, in affine coordinates.
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_DD = (-121665 * pow(121666, _P - 2, _P)) % _P


def _edwards_add(a, b):
    (x1, y1), (x2, y2) = a, b
    t = _DD * x1 * x2 * y1 * y2 % _P
    x3 = (x1 * y2 + x2 * y1) * pow(1 + t, _P - 2, _P) % _P
    y3 = (y1 * y2 + x1 * x2) * pow(1 - t, _P - 2, _P) % _P
    return (x3, y3)


def _scalar_mul(k, point):
    acc = (0, 1)
    for bit in bin(k)[2:]:
        acc = _edwards_add(acc, acc)
        if bit == "1":
            acc = _edwards_add(acc, point)
    return acc


def _decode_point(data):
    if len(data) != 32:
        return None
    n = int.from_bytes(data, "little")
    y, odd = n & ((1 << 255) - 1), n >> 255
    if y >= _P:
        return None
    u, v = (y * y - 1) % _P, (_DD * y * y + 1) % _P
    x = u * pow(v, 3, _P) * pow(u * pow(v, 7, _P), (_P - 5) // 8, _P) % _P
    if (v * x * x - u) % _P:
        x = x * pow(2, (_P - 1) // 4, _P) % _P
        if (v * x * x - u) % _P:
            return None
    if x == 0 and odd:
        return None
    if x % 2 != odd:
        x = _P - x
    return (x, y)


_BY = 4 * pow(5, _P - 2, _P) % _P
_BASE = _decode_point(_BY.to_bytes(32, "little"))


def ed25519_ok(public, message, signature):
    if len(public) != 32 or len(signature) != 64:
        return False
    a, r = _decode_point(public), _decode_point(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % _L
    return _scalar_mul(s, _BASE) == _edwards_add(r, _scalar_mul(k, a))


def _error(message):
    print(f"ERROR {message}", file=sys.stderr)
    sys.exit(2)


def _read_public_key(path):
    try:
        with open(path, encoding="utf-8") as handle:
            fields = handle.read().split()
        if fields[0] != "theustad-ed25519":
            raise ValueError
        key = bytes.fromhex(fields[1])
        if len(key) != 32:
            raise ValueError
        return key
    except (OSError, ValueError, IndexError, UnicodeDecodeError):
        _error(f"not a theustad-ed25519 public key file: {path}")


def check_signature(path, n, last, public):
    """Exit 1 unless the sidecar signs exactly this log's last record."""
    sig_path = path + ".sig"
    if os.path.islink(sig_path) or not os.path.isfile(sig_path):
        print(f"BROKEN: unsigned, no signature file {sig_path}")
        sys.exit(1)
    try:
        with open(sig_path, encoding="utf-8") as handle:
            head = json.load(handle)
        seq, digest, ts, kid = head["seq"], head["hash"], head["ts"], head["key_id"]
        signature = bytes.fromhex(head["sig"])
        if head.get("format") != "theustad-signed-head/1" or head.get("alg") != "ed25519":
            raise ValueError
        if type(seq) is not int or not all(type(v) is str for v in (digest, ts, kid)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError):
        print("BROKEN: signature file is unreadable or malformed")
        sys.exit(1)
    trusted_id = hashlib.sha256(public).hexdigest()[:16]
    if kid != trusted_id:
        print(f"BROKEN: signed by key {kid}, not the trusted key {trusted_id}")
        sys.exit(1)
    body = json.dumps({"hash": digest, "key_id": kid, "seq": seq, "ts": ts},
                      sort_keys=True, separators=(",", ":"))
    if not ed25519_ok(public, ("theustad-signed-head/1\n" + body).encode("utf-8"), signature):
        print("BROKEN: signature does not verify with the trusted key")
        sys.exit(1)
    if seq != n - 1:
        print(f"BROKEN at seq {n - 1}: log ends at seq {n - 1} but the signed head is seq {seq}")
        sys.exit(1)
    if last.get("hash") != digest or last.get("ts") != ts:
        print(f"BROKEN at seq {seq}: last record is not the signed head")
        sys.exit(1)
    print(f"SIGNED: head seq {seq} verified with key {kid}")


def _broken(seq, reason):
    print(f"BROKEN at seq {seq}: {reason}")
    sys.exit(1)


def main(path, public=None):
    prev = "0" * 64
    last = None
    n = 0
    if os.path.islink(path) or not os.path.isfile(path):
        # The library oracle refuses these; a link target can be swapped
        # between the check and the read, so both must reject it.
        print(f"ERROR audit path is not a regular file: {path}", file=sys.stderr)
        sys.exit(2)
    try:
        # Binary mode keeps decoding inside the handler below: a text-mode
        # iterator raises UnicodeDecodeError from the for statement itself.
        handle = open(path, "rb")
    except OSError as error:
        print(f"ERROR cannot read audit chain: {error}", file=sys.stderr)
        sys.exit(2)

    with handle:
        for i, raw in enumerate(handle):
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                _broken(i, "invalid UTF-8")
            try:
                rec = json.loads(line)
            except ValueError:
                _broken(i, "invalid JSON")
            if not isinstance(rec, dict):
                _broken(i, "record is not an object")
            if "hash" not in rec:
                _broken(i, "record has no hash")
            claimed = rec.pop("hash")
            if rec.get("seq") != i:
                _broken(i, "sequence mismatch")
            if rec.get("prev") != prev:
                _broken(i, "prev-link mismatch")
            payload = json.dumps(rec, sort_keys=True, separators=(",", ":"))
            actual = hashlib.sha256((prev + payload).encode("utf-8")).hexdigest()
            if actual != claimed:
                _broken(i, "hash mismatch")
            prev = claimed
            last = {**rec, "hash": claimed}
            n += 1

    if n == 0:
        # A truncated or emptied log must never read as a successful audit.
        print("BROKEN at seq 0: audit chain is empty")
        sys.exit(1)
    if public is not None:
        check_signature(path, n, last, public)
    print(f"VALID: {n} records, root {prev}")
    if public is None:
        print("UNSIGNED: hash chain only; records cut off the end, or a log "
              "rewritten from scratch, are not detectable without --public-key",
              file=sys.stderr)


def _cli(argv):
    args = list(argv)
    public = None
    if "--public-key" in args:
        at = args.index("--public-key")
        if at + 1 >= len(args):
            _error("--public-key needs a file")
        public = _read_public_key(args[at + 1])
        del args[at:at + 2]
    if len(args) > 1:
        _error("usage: verify_chain.py LOG [--public-key FILE]")
    main(args[0] if args else "audit_log.jsonl", public)


if __name__ == "__main__":
    _cli(sys.argv[1:])
