# TheUstad 1.1 hardening: what was open, what changed, what is left

Prepared for Yashwanth (Ash) Gathuku, November 6, 2026. Branch
`theustad/v1.1-hardening`, built on `theustad/all-fixes`. It finishes every
item from the September fix list (F1 to F12) that the November review left
Mostly done, Partial or Not done.

## Summary

| Item | Was | Now | Where |
|---|---|---|---|
| F1 gap: a release after repeated hook faults | printed only to stderr, which the host hides on exit 0 | reaches the user as a system message | `hookadapter.main` |
| F4: RETRY_EXHAUSTED must be loud | Mostly | last verdict kept outside the repo, `status` shows `LAST_VERDICT`, `enroll --strict` never releases | `enrollment.save_last_verdict`, `tests/test_last_verdict.py` |
| F5: integrity of TheUstad's own state | Partial (signing only) | every hook verdict stamped `ASSURANCE FULL` or `DEGRADED` with reasons; anchors | `assurance.py`, `tests/test_assurance.py` |
| F6: hook-settings tampering | Not done | `TAMPERED (HOOK_CONFIG)` mid-session, warning between sessions | `hookconfig.py`, `tests/test_hook_config.py` |
| F8: clean copy | Not done | verifier runs in a copy of the work; `SCOPE_OUTSIDE` | `pristine.py`, `tests/test_pristine.py` |
| F8b: environment | Not done | `TAMPERED (ENV)` on a changed interpreter, package or start-up hook | `envprint.py`, `tests/test_envprint.py` |
| F9: verdict binding | Not done | tree, command, policy, fingerprints, host, version on every verdict; in-toto export | `binding.py`, `tests/test_binding.py`, `docs/ATTESTATION.md` |
| F10: live fixtures | Partial (four hosts recorded, Claude Code from docs) | capture hook, redaction that keeps shape, conformance replay, host matrix | `capture.py`, `tests/test_host_conformance.py`, `docs/HOST_FIXTURES.md` |
| F11: owner amendment | Not done | `theustad.py amend`, owner at a terminal only | `hookadapter.amend_session`, `tests/test_amend.py` |
| F12: ship | Partial | `SECURITY.md`, `CHANGELOG.md`, version 1.1.0, `--version`, README | `tests/test_version.py` |

Test suite: 1,246 passed, 28 skipped (Linux, Python 3.13), up from 1,120 on `all-fixes`. CI passes on Ubuntu (3.10, 3.13), macOS and Windows.

## How each gap worked, and what closes it

### F1 gap and F4: a session that ends unverified must not look like one that passed

Hosts bound how often a Stop hook may send the agent back, and TheUstad
releases a session after its own ceiling so an agent is never trapped. The
release was recorded in the audit chain, but the person watching saw
nothing: a hook that exits 0 has its stderr shown only in a verbose
transcript, so "released after eight faults" looked exactly like a quiet
pass. Now the release goes out as a system message, every Stop decision is
summarised in `last_verdict.json` in the repository's state (outside the
repository), and `status` prints it, marked `UNVERIFIED` when the session
ended without a passing verifier. `--strict` is for unattended use where a
stuck session is better than an unverified one.

### F6: the hook can be switched off from outside the repository

The repository's own host settings were already protected. The user's and
machine's settings were not, and they decide whether TheUstad runs at all.
SessionStart now fingerprints, per host, only the parts of those files that
govern hooks (so a theme change is not a tamper), and Stop refuses to verify
a session in which they changed. TheUstad does not put them back: it does
not own them. A change between sessions cannot be caught by a hook that was
switched off, so it is reported at the next SessionStart instead.

### F8b: the code the tests run on is not all in the repository

The protected files and the canaries hold the tests and the report honest,
but the run also trusts the interpreter, installed packages, pytest's own
files and the start-up hooks Python runs before any test. An agent with a
shell can change those as easily as a test file. The fingerprint covers the
interpreter's bytes, each distribution's record, every start-up hook file,
the content of the test runner's own files, and size and time of every
source file on the search path. The probe that finds the search path runs
with `-S -I`, so no start-up hook runs inside the check itself.

Limit: bytecode caches are skipped, because an honest interpreter writes
them on first import and nothing can tell that write from a planted one.

### F8: files git ignores reached the verifier unreviewed

Run in place, the verifier saw caches, build output and anything else git
ignores, which no reviewer reads and the agent can write freely. The
verifier now runs in a fresh copy: protected files from the frozen snapshot,
the agent's work as git lists it, nothing ignored unless the owner names it
with `--carry`. With `--editable`, a change outside the scope is not applied
and is reported as `SCOPE_OUTSIDE`, to the agent and in the audit chain.

The copy arms only after a calibration run inside it records the same tests
and outcomes as the census baseline. If the tests need an ignored file, it
stands down and says so, naming `--carry`, rather than failing honest work.
The baseline blobs live in the repository's object store, where the agent
can write, so each one is checked against its object id before use.

### F9: a verdict could be lifted onto anything

A record that says VERIFIED, without what it was reached on, could be
quoted against another tree, command or policy. Each verdict now carries
the git tree id of exactly what ran (the copy, or git's view of the working
tree; a tampered round is bound to the tree the agent left, before the
restore), hashes of the pinned command and the policy, both fingerprints,
the host, the version and the model when the host names one. It is inside
the record hash, so changing any of it changes the chain. The tree id is
computed so that, without git filters, it equals `git write-tree` after
`git add -A`: a reviewer can compare it with a commit's tree.
`verify-chain` checks each binding against the policy recorded at
SessionStart (or the last owner amendment) and the policy stored on disk.
`export --format intoto` writes a Statement any in-toto tooling can carry.

### F5: TheUstad's state lives in the agent's account

This is the one that cannot be fixed from inside TheUstad. The state, the
chain and by default the signing key are in the same OS account as the
agent. What 1.1 does is make the condition visible on every verdict instead
of in a README paragraph. `FULL` needs every protection armed for the
session and, for Claude Code, settings that keep sandboxed commands and the
file tools out of TheUstad's state and away from the key: sandbox on and
failing closed, no unsandboxed retry, no excluded commands, an Edit deny on
the state and a Read deny on the key directory, and not `bypassPermissions`.
I read the current Claude Code sandbox documentation for this (retrieved
November 6, 2026): Read and Edit deny rules feed the sandbox as well as the
file tools, sandboxed commands write only to the working directory and
added directories by default, and the file tools are governed by permission
rules, not the sandbox. `enroll` and `status` print the exact settings.

Anchors close the remaining hole for the honest owner: `theustad.py anchor`
prints each chain's head; kept somewhere the agent cannot write, it lets
`verify-chain --anchor` show a chain later cut short or rewritten, even one
re-signed with a stolen key.

### F11: the owner needs a way to change the tests

Without one, a legitimate test change mid-session is TAMPERED and undone,
which pushes owners to turn protection off. `amend` shows the diff of the
protected files, needs a person at a terminal to type `AMEND`, takes the
whole baseline again (frozen files, pin, census, canaries, clean copy, both
fingerprints) and records an `amend` entry with the reason. From an agent's
tool call, which has no terminal, it refuses; under `ASSURANCE FULL` the
agent cannot write the state at all.

### F10: Claude Code's payloads were still documentation-derived

Codex, Copilot, Gemini and Grok fixtures were recorded from the binaries.
Claude Code's were taken from its documentation. Recording needs a real
signed-in session, which is yours to run. `theustad.py capture` makes that a
ten-minute job: a hook that only records, redacting free text, ids and your
home directory while keeping every key and type, so the capture parses
exactly as the original. Anything you commit under
`tests/fixtures/hooks/claude/captured/` is replayed through the adapter by
the conformance test.

## Fresh install

Built as a wheel (`theustad-1.1.0-py3-none-any.whl`), installed into a new
virtual environment with an empty home directory, and run through hook mode
on a new git repository with the `theustad` command:

| Step | Result |
|---|---|
| `theustad --version` | `theustad 1.1.0` |
| `enroll` | key created, assurance gaps listed |
| Stop with a broken fix | `FALSIFIED`, exit 2 |
| Stop with the real fix, recommended settings in place | `VERIFIED`, `ASSURANCE FULL` |
| Same, in `bypassPermissions` mode | `VERIFIED`, `ASSURANCE DEGRADED: the session runs in bypassPermissions mode` |
| `export --format intoto` | subject `gitTree` equal to `git rev-parse HEAD^{tree}` |
| `verify-chain --anchor` | `VALID`, signed head |

## What I decided, and my opinion

- **The clean copy is on by default** for pytest verifiers in git working
  trees. It is the change most likely to produce a false block on a real
  repository, which is why it calibrates first and stands down out loud.
  Expect `--carry` to be the most common support question.
- **Assurance is strict on purpose.** A default install will say DEGRADED,
  and that is the honest answer. I would rather a user see DEGRADED with
  the two lines to fix it than read FULL into silence.
- **Other hosts are DEGRADED until their isolation is read.** Codex's
  workspace-write sandbox would probably qualify; I did not claim it without
  reading its settings model properly.
- **No change to `chain.py`.** Amendments, pins and canaries are `session`
  records with an `event` field, so `theustad-verify` stays byte-identical
  and needs no release.

## Public release (November 7, 2026)

- **License:** PolyForm Noncommercial 1.0.0, chosen by Ash. The LICENSE is
  the PolyForm Project's text, unmodified, after the Required Notice line.
  Commercial use needs a license from the author.
- **Claude Code recorded live.** Two headless sessions of Claude Code 2.1.319
  on a throwaway repository found two real bugs, both fixed with regression
  tests: an agent's own test run wrote `tests/__pycache__` and an honest
  repair was reported TAMPERED; and the plugin copy plus a settings copy
  judged one stop in parallel and broke the audit chain. The second session,
  after the fixes, with two copies installed: one baseline, one VERIFIED
  verdict, chain valid and signed.
- **Release workflow:** tag-triggered, trusted publishing to PyPI behind a
  protected environment; steps in `docs/RELEASING.md`.
- **Cost of the bytecode fix:** each verifier run compiles from source
  (about half a second more per run on this machine); the test suite went
  from about 5 to about 10 minutes. A persistent cache of hash-checked
  bytecode for the interpreter's own files would win most of it back.

## What is left, and whose call it is

- **The switches (yours):** merge the release PR, make both repositories
  public, set up PyPI trusted publishing and the `pypi` environment, push
  the tag, approve the publish. All in `docs/RELEASING.md`.
- **A contact for commercial licenses (yours):** the docs point to your
  GitHub profile; a business email would be better.
- **Old plugin copies (yours):** the TheUstad plugin uploaded to your
  Claude account is 1.0.0 and does not take the new lock; replace it.
- **Not done, and not claimed:** reading isolation settings for Codex,
  Copilot, Gemini and Grok; DSSE signing of exported Statements; tools
  beyond Bash and the file tools (an MCP server that writes files) in the
  assurance check.
