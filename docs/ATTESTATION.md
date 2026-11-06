# Verdict bindings and the in-toto export

Every verdict TheUstad records (hook mode, the wrapper and the Python API)
carries a `binding`: what the verdict was reached on. The binding is part of
the record's data, so it sits inside the record's SHA-256 and the hash chain;
changing any input changes the record hash, and `verify-chain` checks that.

## The binding

| Field | Meaning |
|---|---|
| `tree` | Git tree id of exactly what the verifier ran on, or `null` outside a git working tree. |
| `tree_basis` | `clean_copy` (the copy built for the run, see `pristine.py`) or `working_tree` (git's view of the working tree). |
| `verifier_argv_sha256` | SHA-256 of the command as run (JSON array), pinned configuration included. |
| `policy_sha256` | SHA-256 of the policy the session was bound to (canonical JSON). |
| `environment_sha256` | Digest of the Python environment fingerprint taken at the baseline (`envprint.py`), or `null`. |
| `hook_config_sha256` | Digest of the host hook-settings fingerprint taken at SessionStart (`hookconfig.py`), or `null`. |
| `host` | `claude`, `codex`, `copilot`, `gemini`, `grok`, `wrapper` or `ci`. |
| `theustad_version` | The TheUstad version that recorded it. |
| `model` | The model id when the host names one, else `null`. |

The tree id is computed from the bytes TheUstad read, with no git filters.
For a repository without clean filters or line-ending conversion it equals
`git write-tree` after `git add -A`, so a reviewer can check that a verdict
covers a commit:

```sh
git rev-parse <commit>^{tree}     # compare with predicate.binding.tree
```

## `verify-chain`

Besides the hash chain and the signed head, `verify-chain` now checks every
verdict's binding: that it is well formed, and that its `policy_sha256` is the
policy in force at that point of the session (the one recorded at
SessionStart, or the one an owner `amend` set) and the one stored for the
session. A binding that fails is reported as `BINDING` and the command exits 2.

## `export --format intoto`

```sh
python theustad.py export --repo /path/to/repo --format intoto
python theustad.py export --audit /path/to/audit_*.jsonl --seq 7 --format intoto -o verdict.json
```

It refuses to export from a chain that does not verify. The output is an
[in-toto Statement v1](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md):

```json
{
  "_type": "https://in-toto.io/Statement/v1",
  "subject": [{"name": "repo", "digest": {"gitTree": "<tree id>"}}],
  "predicateType": "https://github.com/YashwanthGathuku/theustad/blob/master/docs/ATTESTATION.md#verdict-v1",
  "predicate": {
    "verdict": "VERIFIED",
    "final": false,
    "round": 1,
    "time": "2026-11-06T21:30:00+00:00",
    "binding": {"tree": "...", "tree_basis": "clean_copy", "...": "..."},
    "audit": {"path": "...", "seq": 7, "record_sha256": "...", "signed_head": {"...": "..."}}
  }
}
```

### Predicate `verdict-v1`

- `verdict`: the TheUstad verdict (`VERIFIED`, `FALSIFIED`, `TAMPERED`, `PASS_NO_CLAIM`, `RETRY_EXHAUSTED`, ...).
- `final`: `true` for a session-ending record (`RETRY_EXHAUSTED`).
- `round`, `time`: as in the audit record.
- `binding`: as above.
- `audit`: where the record lives, its sequence number and hash, and the
  signed chain head when the chain is signed. The record hash links the
  Statement to the chain; the Statement itself is not signed. Wrap it in a
  DSSE envelope with your own signing tooling if it has to travel on its own.
- Optional, when the record has them: `census`, `census_detail`,
  `verifier_exit_code`, `claims`, `stage`.

## Limits

- The tree covers the files git lists (tracked and untracked, not ignored),
  plus files carried with `--carry`. Virtual environments inside the
  repository are left out; the environment fingerprint answers for them.
- Outside a git working tree there is no tree id, and `export` refuses.
- A same-user agent can still rewrite TheUstad's state and re-hash the chain
  unless the chain is signed with a key it cannot read and the head is
  anchored elsewhere; see SECURITY.md and the assurance level on each verdict.
