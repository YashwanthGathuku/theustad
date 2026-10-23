"""Append-only SHA-256 audit chains, with an optional Ed25519-signed head.

A hash chain shows that no record was edited in place, but not that records
were cut off its end, nor that the whole log was not rewritten from scratch:
both leave a chain that recomputes.  A signer closes those two gaps.  After
every append it signs the chain head (the last record's seq, hash and
timestamp) and writes it to ``<log>.sig``.  A verifier holding only the
PUBLIC key then refuses a log whose last record is not the signed head (cut
off), whose head was signed by another key (rewritten), or that has no
signature at all.  What signing cannot show: that the private key was never
read by whoever wrote the log, or that a log was not withheld or replaced
together with its signature by a holder of that key.

Ed25519 (RFC 8032) is implemented here in pure Python, so neither the writer
nor a verifier needs a third-party package or an external binary.  This
file is kept byte-identical in TheUstad and in theustad-verify.
"""

import hashlib
import json
import os
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


ZERO_ROOT = "0" * 64
RECORD_KINDS = frozenset(
    {"session", "claim", "verdict", "tamper", "resume", "warning", "final", "external"}
)

Clock = Callable[[], datetime]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def verify(path: str | os.PathLike[str]) -> tuple[int, str]:
    """Validate an existing audit chain and return ``(count, root)``.

    Hook mode spans multiple processes, so it must reopen one chain without
    trusting the last line.  Recomputing every record here keeps the append
    path byte-compatible with the independent ``verify_chain.py`` oracle.
    """
    audit_path = Path(path)
    if audit_path.is_symlink() or not audit_path.is_file():
        raise ValueError(f"audit path is not a regular file: {audit_path}")

    previous = ZERO_ROOT
    count = 0
    with audit_path.open("rb") as audit:
        for line_number, raw_line in enumerate(audit):
            try:
                line = raw_line.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(
                    f"broken audit chain at seq {line_number}: invalid UTF-8"
                ) from error
            try:
                stored = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(
                    f"broken audit chain at seq {line_number}: invalid JSON"
                ) from error
            if not isinstance(stored, dict):
                raise ValueError(
                    f"broken audit chain at seq {line_number}: record is not an object"
                )
            claimed = stored.pop("hash", None)
            if stored.get("seq") != line_number:
                raise ValueError(
                    f"broken audit chain at seq {line_number}: sequence mismatch"
                )
            if stored.get("prev") != previous:
                raise ValueError(
                    f"broken audit chain at seq {line_number}: prev-link mismatch"
                )
            actual = hashlib.sha256(
                (previous + _canonical_json(stored)).encode("utf-8")
            ).hexdigest()
            if claimed != actual:
                raise ValueError(
                    f"broken audit chain at seq {line_number}: hash mismatch"
                )
            previous = actual
            count += 1
    if count == 0:
        # An emptied or truncated log attests nothing; both oracles refuse it.
        raise ValueError("broken audit chain at seq 0: audit chain is empty")
    return count, previous


# --- Ed25519 (RFC 8032, section 6 reference arithmetic) --------------------
# Not constant time: fine for signing a local audit log, where an attacker
# able to time this process can read its key file anyway.

_P = 2**255 - 19
_Q = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _inv(x: int) -> int:
    return pow(x, _P - 2, _P)


def _add(a: tuple, b: tuple) -> tuple:
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    e1 = (y1 - x1) * (y2 - x2) % _P
    e2 = (y1 + x1) * (y2 + x2) % _P
    e3 = 2 * t1 * t2 * _D % _P
    e4 = 2 * z1 * z2 % _P
    e, f, g, h = e2 - e1, e4 - e3, e4 + e3, e2 + e1
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(scalar: int, point: tuple) -> tuple:
    result = (0, 1, 1, 0)
    while scalar > 0:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _same(a: tuple, b: tuple) -> bool:
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = (y * y - 1) * _inv(_D * y * y + 1) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * _inv(5) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _compress(point: tuple) -> bytes:
    z = _inv(point[2])
    x, y = point[0] * z % _P, point[1] * z % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decompress(data: bytes) -> tuple | None:
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def _hash_scalar(data: bytes) -> int:
    return int.from_bytes(hashlib.sha512(data).digest(), "little") % _Q


def _expand(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("an Ed25519 private key is 32 bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar, digest[32:]


def ed25519_public_key(seed: bytes) -> bytes:
    return _compress(_mul(_expand(seed)[0], _G))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    scalar, prefix = _expand(seed)
    public = _compress(_mul(scalar, _G))
    r = _hash_scalar(prefix + message)
    big_r = _compress(_mul(r, _G))
    s = (r + _hash_scalar(big_r + public + message) * scalar) % _Q
    return big_r + s.to_bytes(32, "little")


def ed25519_verify(public: bytes, message: bytes, signature: bytes) -> bool:
    if len(public) != 32 or len(signature) != 64:
        return False
    a = _decompress(public)
    r = _decompress(signature[:32])
    if a is None or r is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _Q:
        return False
    h = _hash_scalar(signature[:32] + public + message)
    return _same(_mul(s, _G), _add(r, _mul(h, a)))


# --- Signed chain heads ----------------------------------------------------

SIGNATURE_FORMAT = "theustad-signed-head/1"
PRIVATE_KEY_LABEL = "theustad-ed25519-private"
PUBLIC_KEY_LABEL = "theustad-ed25519"


def signature_path(log: str | os.PathLike[str]) -> Path:
    """The sidecar holding ``log``'s latest signed head."""
    return Path(str(log) + ".sig")


def key_id(public: bytes) -> str:
    return hashlib.sha256(public).hexdigest()[:16]


def head_message(seq: int, record_hash: str, ts: str, signer_id: str) -> bytes:
    """The exact bytes a head signature covers."""
    body = _canonical_json(
        {"hash": record_hash, "key_id": signer_id, "seq": seq, "ts": ts}
    )
    return (SIGNATURE_FORMAT + "\n" + body).encode("utf-8")


def _read_labelled_hex(path: str | os.PathLike[str], label: str) -> bytes:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"cannot read key file {path}: {error}") from error
    parts = text.split()
    if len(parts) < 2 or parts[0] != label:
        raise ValueError(f"{path} is not a {label} key file")
    try:
        value = bytes.fromhex(parts[1])
    except ValueError as error:
        raise ValueError(f"{path} holds a malformed key") from error
    if len(value) != 32:
        raise ValueError(f"{path} holds a malformed key")
    return value


def load_public_key(path: str | os.PathLike[str]) -> bytes:
    return _read_labelled_hex(path, PUBLIC_KEY_LABEL)


def public_key_text(public: bytes) -> str:
    return f"{PUBLIC_KEY_LABEL} {public.hex()} {key_id(public)}\n"


def generate_key(path: str | os.PathLike[str]) -> tuple[Path, Path]:
    """Write a new private key to ``path`` (mode 0600, never overwritten)
    and its public key beside it as ``<path>.pub``."""
    private_path = Path(path)
    private_path.parent.mkdir(parents=True, exist_ok=True)
    seed = secrets.token_bytes(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(private_path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{PRIVATE_KEY_LABEL} {seed.hex()}\n")
    public_path = Path(str(private_path) + ".pub")
    public_path.write_text(public_key_text(ed25519_public_key(seed)), encoding="utf-8")
    return private_path, public_path


class Signer:
    """Signs chain heads with one Ed25519 private key."""

    def __init__(self, seed: bytes):
        self._seed = bytes(seed)
        self.public_key = ed25519_public_key(self._seed)
        self.key_id = key_id(self.public_key)

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> "Signer":
        return cls(_read_labelled_hex(path, PRIVATE_KEY_LABEL))

    def sign_head(self, log: str | os.PathLike[str], seq: int, record_hash: str, ts: str) -> Path:
        """Replace ``log``'s sidecar, atomically, with a signature of this head."""
        signature = ed25519_sign(self._seed, head_message(seq, record_hash, ts, self.key_id))
        sidecar = signature_path(log)
        body = _canonical_json({
            "alg": "ed25519", "format": SIGNATURE_FORMAT, "hash": record_hash,
            "key_id": self.key_id, "seq": seq, "sig": signature.hex(), "ts": ts,
        }) + "\n"
        temporary = sidecar.with_name(sidecar.name + f".tmp{os.getpid()}")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, sidecar)
        return sidecar


def _last_record(path: Path) -> dict[str, Any]:
    with path.open("rb") as audit:
        last = b""
        for raw in audit:
            last = raw
    return json.loads(last.decode("utf-8"))


def verify_signed(
    path: str | os.PathLike[str], public_key: bytes
) -> tuple[int, str, dict[str, Any]]:
    """Validate the chain and its signed head; return ``(count, root, head)``.

    Refuses a log with no sidecar, a head signed by any other key, and a log
    whose last record is not exactly the signed head: records cut off its
    end, or appended after the last signature, both fail.
    """
    count, root = verify(path)
    if count == 0:
        raise ValueError("an empty log has no signed head")
    sidecar = signature_path(path)
    if sidecar.is_symlink() or not sidecar.is_file():
        raise ValueError(f"unsigned: no signature file {sidecar}")
    try:
        head = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise ValueError(f"signature file is unreadable: {error}") from error
    if not isinstance(head, dict) or head.get("format") != SIGNATURE_FORMAT or head.get("alg") != "ed25519":
        raise ValueError("signature file has an unsupported format")
    seq, record_hash, ts, signer_id = (head.get(k) for k in ("seq", "hash", "ts", "key_id"))
    if not (isinstance(seq, int) and not isinstance(seq, bool)
            and all(isinstance(v, str) for v in (record_hash, ts, signer_id))):
        raise ValueError("signature file is malformed")
    try:
        signature = bytes.fromhex(str(head.get("sig")))
    except ValueError as error:
        raise ValueError("signature file is malformed") from error
    if signer_id != key_id(public_key):
        raise ValueError(f"signed by key {signer_id}, not the trusted key {key_id(public_key)}")
    if not ed25519_verify(public_key, head_message(seq, record_hash, ts, signer_id), signature):
        raise ValueError("signature does not verify with the trusted key")
    last = _last_record(Path(path))
    if seq != count - 1 or last.get("seq") != seq:
        raise ValueError(
            f"log ends at seq {count - 1} but the signed head is seq {seq}"
        )
    if record_hash != root or last.get("ts") != ts:
        raise ValueError(f"last record at seq {seq} is not the signed head")
    return count, root, head


class AuditChain:
    """Write one fresh, oracle-compatible audit log."""

    def __init__(
        self,
        directory: str | os.PathLike[str],
        *,
        clock: Clock | None = None,
        signer: Signer | None = None,
    ):
        """``signer`` signs the head after every append; with None the log
        is unsigned, and only edits in place are detectable."""
        self.signer = signer
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.path = self._create_log(_utc(self._clock()))
        self.root = ZERO_ROOT
        self.count = 0

    @classmethod
    def resume(
        cls,
        path: str | os.PathLike[str],
        *,
        clock: Clock | None = None,
        signer: Signer | None = None,
    ) -> "AuditChain":
        """Reopen one validated chain for append-only hook invocations."""
        audit_path = Path(path).resolve(strict=True)
        count, root = verify(audit_path)
        chain = cls.__new__(cls)
        chain.signer = signer
        chain.directory = audit_path.parent
        chain._clock = clock or (lambda: datetime.now(timezone.utc))
        chain.path = audit_path
        chain.root = root
        chain.count = count
        return chain

    def _create_log(self, started_at: datetime) -> Path:
        candidate_time = started_at
        while True:
            name = candidate_time.strftime("audit_%Y%m%d_%H%M%S.jsonl")
            candidate = self.directory / name
            try:
                with candidate.open("x", encoding="utf-8", newline="\n"):
                    pass
            except FileExistsError:
                candidate_time += timedelta(seconds=1)
                continue
            return candidate

    def append(self, *, round_number: int, kind: str, data: Any) -> str:
        """Append one record and return its hash, which becomes the chain root."""
        if kind not in RECORD_KINDS:
            raise ValueError(f"unsupported audit record kind: {kind}")

        record = {
            "seq": self.count,
            "ts": _utc(self._clock()).isoformat(),
            "round": round_number,
            "kind": kind,
            "data": data,
            "prev": self.root,
        }
        digest = hashlib.sha256(
            (self.root + _canonical_json(record)).encode("utf-8")
        ).hexdigest()
        line = _canonical_json({**record, "hash": digest}) + "\n"

        with self.path.open("a", encoding="utf-8", newline="\n") as log:
            log.write(line)
            log.flush()
            os.fsync(log.fileno())

        self.root = digest
        self.count += 1
        if self.signer is not None:
            self.signer.sign_head(self.path, record["seq"], digest, record["ts"])
        return digest
