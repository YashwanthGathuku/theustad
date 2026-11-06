"""What a verdict was reached on (F9), and its export as an in-toto Statement.

A verdict record that says only "VERIFIED" can be lifted onto any other
tree, verifier or policy.  Every verdict TheUstad records now carries a
``binding``:

- ``tree``: the git tree id of exactly what the verifier ran on, and
  ``tree_basis``: ``clean_copy`` (the copy pristine.py built) or
  ``working_tree`` (git's view of the working tree).  It is computed with
  ``--no-filters`` from the bytes TheUstad read, so for a repository with no
  clean filters or line-ending conversion it equals ``git write-tree`` after
  ``git add -A``, and a reviewer can compare it with a commit's tree
  (``git rev-parse <commit>^{tree}``) to see that a verdict covers that commit.
- ``verifier_argv_sha256``: the command as run, with the pinned configuration;
- ``policy_sha256``: the enrollment policy the session was bound to;
- ``environment_sha256`` and ``hook_config_sha256``: the fingerprints
  envprint.py and hookconfig.py took at SessionStart;
- ``host``, ``theustad_version`` and ``model`` (when the host names one).

The binding is part of the record's data, so it is inside the record's hash
and the chain: changing any input changes the record hash.  ``export``
turns one verdict record into an in-toto Statement v1 whose subject is the
tree (``gitTree``); signing the Statement is left to the tooling that
consumes it.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import __version__

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = (
    "https://github.com/YashwanthGathuku/theustad/blob/master/docs/ATTESTATION.md#verdict-v1"
)
TREE_BASES = ("clean_copy", "working_tree")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_TREE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
FIELDS = (
    "tree",
    "tree_basis",
    "verifier_argv_sha256",
    "policy_sha256",
    "environment_sha256",
    "hook_config_sha256",
    "host",
    "theustad_version",
    "model",
)


def digest_json(value: Any) -> str:
    """SHA-256 of ``value`` as canonical JSON."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make(
    *,
    tree: str | None,
    tree_basis: str | None,
    verifier_argv: Sequence[str],
    policy: Mapping[str, Any] | None,
    environment: str | None,
    hook_config: str | None,
    host: str,
    model: str | None = None,
) -> dict[str, Any]:
    if tree is not None and tree_basis not in TREE_BASES:
        raise ValueError(f"unknown tree basis: {tree_basis!r}")
    return {
        "tree": tree,
        "tree_basis": tree_basis if tree is not None else None,
        "verifier_argv_sha256": digest_json(list(verifier_argv)),
        "policy_sha256": digest_json(dict(policy)) if policy is not None else None,
        "environment_sha256": environment,
        "hook_config_sha256": hook_config,
        "host": host,
        "theustad_version": __version__,
        "model": model,
    }


def problems(binding: Any) -> list[str]:
    """Why ``binding`` is not a well-formed binding; empty when it is."""
    if not isinstance(binding, dict):
        return ["binding is not an object"]
    found = []
    missing = [name for name in FIELDS if name not in binding]
    if missing:
        found.append(f"missing {', '.join(missing)}")
    tree = binding.get("tree")
    if tree is not None and not (isinstance(tree, str) and _TREE.fullmatch(tree)):
        found.append("tree is not a git object id")
    if tree is not None and binding.get("tree_basis") not in TREE_BASES:
        found.append("tree_basis is not one of " + ", ".join(TREE_BASES))
    for name in ("verifier_argv_sha256",):
        if not (isinstance(binding.get(name), str) and _HEX64.fullmatch(binding[name])):
            found.append(f"{name} is not a SHA-256")
    for name in ("policy_sha256", "environment_sha256", "hook_config_sha256"):
        value = binding.get(name)
        if value is not None and not (isinstance(value, str) and _HEX64.fullmatch(value)):
            found.append(f"{name} is not a SHA-256")
    if not isinstance(binding.get("host"), str) or not binding.get("host"):
        found.append("host is not named")
    return found


def records(path: str | Path) -> list[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as log:
        return [json.loads(line) for line in log if line.strip()]


def decisions(entries: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The verdict and final records of one chain, in order."""
    return [entry for entry in entries if entry.get("kind") in ("verdict", "final")]


def statement(
    entry: Mapping[str, Any],
    *,
    subject_name: str,
    audit_path: str | Path,
    signed_head: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """An in-toto Statement v1 for one verdict record."""
    data = entry.get("data") or {}
    binding = data.get("binding")
    issues = problems(binding)
    if issues:
        raise ValueError(f"record {entry.get('seq')} has no usable binding: {'; '.join(issues)}")
    if not binding.get("tree"):
        raise ValueError(
            f"record {entry.get('seq')} names no tree (the repository is not a git "
            "working tree), so there is no subject to attest"
        )
    predicate: dict[str, Any] = {
        "verdict": data.get("verdict"),
        "final": entry.get("kind") == "final",
        "round": entry.get("round"),
        "time": entry.get("ts"),
        "binding": dict(binding),
        "audit": {
            "path": str(audit_path),
            "seq": entry.get("seq"),
            "record_sha256": entry.get("hash"),
        },
    }
    for name in ("census", "census_detail", "verifier_exit_code", "claims", "stage"):
        if name in data:
            predicate[name] = data[name]
    if signed_head is not None:
        predicate["audit"]["signed_head"] = dict(signed_head)
    return {
        "_type": STATEMENT_TYPE,
        "subject": [{"name": subject_name, "digest": {"gitTree": binding["tree"]}}],
        "predicateType": PREDICATE_TYPE,
        "predicate": predicate,
    }
