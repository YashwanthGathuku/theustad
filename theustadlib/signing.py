"""Where the audit signing key lives, and how TheUstad loads it.

The private key signs each audit log's head (see ``chain.Signer``); the
public key is all a verifier needs.  By default the pair lives outside every
repository, under the TheUstad state root:

    $THEUSTAD_HOME/keys/audit_signing.key      private, mode 0600, dir 0700
    $THEUSTAD_HOME/keys/audit_signing.key.pub  public, safe to share

``THEUSTAD_SIGNING_KEY`` names another private key file instead; its public
key is expected at ``<that path>.pub``.  ``theustad enroll`` creates the
default pair when none exists.  With no key, logs are written unsigned and
every command that reports on them says so.

Limit: the key is only as private as the account that owns it.  An agent
running as the same OS user can read it and sign a rewritten log.  Real
separation needs the key held by another user, another machine, or a CI
secret the agent never sees.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import enrollment
from .chain import Signer, generate_key, load_public_key

KEY_ENV = "THEUSTAD_SIGNING_KEY"
UNSIGNED_WARNING = (
    "UNSIGNED audit logs: no signing key is configured, so records cut off "
    "the end of a log, or a log rewritten from scratch, cannot be detected; "
    "run `theustad enroll` or set " + KEY_ENV
)


def key_path() -> Path:
    configured = os.environ.get(KEY_ENV)
    if configured:
        return Path(configured).expanduser().resolve(strict=False)
    return enrollment.home() / "keys" / "audit_signing.key"


def public_key_path() -> Path:
    return Path(str(key_path()) + ".pub")


def _inside(path: Path, repo: str | os.PathLike[str] | None) -> bool:
    if repo is None:
        return False
    root = Path(repo).expanduser().resolve(strict=False)
    return path == root or root in path.parents


def load_signer(repo: str | os.PathLike[str] | None = None) -> Signer | None:
    """Return the configured signer, or None to run unsigned.

    A key that is named by ``THEUSTAD_SIGNING_KEY`` but unreadable, or any
    key inside the supervised repository, is an error, never a silent
    fall-back to unsigned logs.
    """
    path = key_path()
    if _inside(path, repo):
        raise ValueError(f"the signing key must live outside the repository: {path}")
    if not path.exists() and not os.environ.get(KEY_ENV):
        return None
    return Signer.from_file(path)


def trusted_public_key() -> bytes | None:
    path = public_key_path()
    if not path.exists():
        return None
    return load_public_key(path)


def ensure_key() -> tuple[Path, bool]:
    """Create the key pair if missing; return ``(private path, created)``."""
    path = key_path()
    if path.exists():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    generate_key(path)
    return path, True

