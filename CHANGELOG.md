# Changelog

## 1.1.0

The release that closes the ways around a verdict found in the 1.0 review,
makes every verdict say what it rests on, and is the first public release.

### Added

- **Verdict matrix.** `tests/matrix` runs six project layouts through the
  attacks and the honest fixes, on the wrapper's clean copy, the wrapper in
  place, hook mode, and `ci.run_check`. An attack must end `TAMPERED` or
  `FALSIFIED` with the baseline test file byte-identical afterwards. Honest
  work must end `VERIFIED`. `scripts/matrix_report.py` writes the table to
  `docs/MATRIX.md`.
- **Judged sections.** `pyproject.toml`, `setup.cfg` and `tox.ini` stay
  protected, but a change is compared by the tables that decide how the
  tests run, not by the whole file. For `pyproject.toml` those tables are
  `tool.pytest`, `tool.pytest.ini_options`, `tool.coverage.*` and
  `tool.tox`. Python 3.10 has no `tomllib`, so `pyproject.toml` stays a
  whole-file comparison there. For `setup.cfg`, `tool:pytest` and
  `coverage:*`. For `tox.ini`, `pytest` and `testenv*`. A change outside
  those tables is kept, and the round reports `CONFIG_EDITED <file>:
  <tables>` on the console and as an audit warning. A change inside them,
  or a file that no longer parses, is `TAMPERED`: the whole file is
  restored and the agent's version is kept aside. The clean copy uses the
  agent's file when only unjudged tables changed. The pull request check
  applies the same rule to modified files. Wrapper, Python API, hook mode
  and the pull request check.
- **Configuration pin.** pytest is held to the configuration file the
  baseline uses, so a higher-precedence file added later (`pytest.toml`,
  `.pytest.ini` and the rest) is not read. The pinned file is protected.
- **Secret canary tests.** Each run includes must-fail tests named
  from a per-run secret passed through an inherited pipe. On Windows the
  child receives the pipe's OS handle. A forged report or
  rewritten outcomes cannot know which tests must fail, so they show:
  `TAMPERED` with `CANARY_EXIT`, `CANARY_MISSING` or `CANARY_ALTERED`. In the
  wrapper, the Python API, hook mode and the pull request check.
- **Clean copy (F8).** The verifier runs in a fresh copy of the work, built
  in TheUstad's state: protected files from the frozen snapshot, the agent's
  work as git lists it, nothing git ignores unless named with `--carry`.
  `--editable` limits which changes are applied; the rest are reported as
  `SCOPE_OUTSIDE`. Proved against the census before it arms; `--no-pristine`
  turns it off.
- **Environment fingerprint (F8b).** The interpreter, installed
  distributions, start-up hooks and the test runner's own files are
  fingerprinted at the baseline; a change is `TAMPERED` (`ENV`).
- **Hook-settings fingerprint (F6).** The user and machine settings that
  decide whether TheUstad's hooks run are fingerprinted per host; a change
  mid-session is `TAMPERED` (`HOOK_CONFIG`), and a change between sessions is
  reported at the next SessionStart.
- **Verdict binding and in-toto export (F9).** Every verdict records the git
  tree it was reached on, the command, the policy, both fingerprints, the
  host and the version. `verify-chain` checks the bindings;
  `theustad.py export --format intoto` writes an in-toto Statement v1. See
  `docs/ATTESTATION.md`.
- **Assurance (F5).** Every hook verdict is stamped `ASSURANCE FULL` or
  `ASSURANCE DEGRADED` with the reasons, from TheUstad's own protections and,
  for Claude Code, from its sandbox and permission settings. `enroll` and
  `status` print the settings that make it `FULL`. See `SECURITY.md`.
- **Anchors.** `theustad.py anchor` prints each chain's head;
  `verify-chain --anchor FILE` shows a chain later cut short or rewritten.
- **Owner amendments (F11).** `theustad.py amend` lets the owner, at an
  interactive terminal, accept changed acceptance tests mid-session; the
  baseline is taken again and the reason recorded.
- **Test files are protected wherever they live.** The default patterns name
  `tests/**` at the repository root, so a project with its tests inside the
  package, under `src/` or beside the code had them unprotected: a weakened
  test was `VERIFIED`. The census report already says which modules tests
  are collected from; TheUstad now maps those back to files and protects
  what the patterns missed, before the agent's first edit (`PROTECTED +N
  ...`). A directory named `tests` or `test` is protected whole; a
  `test_*.py`, `*_test.py` or `tests.py` beside application code is
  protected by the shape of its name in that directory (`pkg/test_*.py`),
  which leaves the code beside it editable and treats a test file added
  there later like one added under `tests/`. Other files tests are collected
  from (a module with doctests) are reported, not frozen. Wrapper, Python
  API, hook mode and the pull request check; pytest only, like the census.
  Not covered: a new test file in a directory that held no test at the
  baseline is collected like any other new file (see `SECURITY.md`).
- **A new test file is not tampering.** In the wrapper, the Python API and
  hook mode a new file under a protected directory was `TAMPERED` and
  deleted, so an agent asked to write a test could never finish. New files
  now stay where they are and are left out of the run that decides the
  verdict (`EXCLUDED ...`, audit reason `ADDED_EXCLUDED`), as the pull
  request check has always done. A new file that changes how the existing
  tests run is still `TAMPERED`: a `conftest.py` beside existing tests, a
  module shadowing pytest, a configuration file or agent settings named by
  the patterns. `Check.additions` lists the new files.
- **Nothing the agent wrote is destroyed.** Before a `TAMPERED` verdict puts
  the baseline back, the agent's version of the protected files is kept in
  TheUstad's state (`SET_ASIDE <directory>`, `Check.set_aside`). `theustad.py
  amend --apply-set-aside` puts that version back for the owner to review
  and accept; declining restores the baseline.
- **Uncommitted protected files are named.** In a git working tree, the
  baseline says which protected files are new or changed since the last
  commit, because they are the judge from then on.
- **Completion status line.** The agent can end its final message with
  `THEUSTAD_STATUS: COMPLETE`, `THEUSTAD_STATUS: INCOMPLETE`, or
  `THEUSTAD_STATUS: BLOCKED <reason>`. Only the last non-empty line counts,
  and a line inside a code fence or a quote does not. COMPLETE is a claim;
  the other two are not, whatever the prose says. With no line, keyword
  matching is unchanged. Verdict records in the wrapper and hook mode say
  `claim_source` `status_line` or `keywords`. The wrapper, SessionStart,
  block messages, and the skill files tell the agent the same sentence.
  `enroll --require-status` (and the wrapper's `--require-status`) treats a
  missing line as no claim: a passing verifier is `PASS_NO_CLAIM` and the
  message asks for the line. The pull request check has no agent message,
  so it does not read a status line.
- **Verifier preflight.** A verifier that cannot run the project's tests is
  no longer accepted in silence. TheUstad runs the command once first. A
  pytest command is usable on exit 0 or 1, and on exit 2 when pytest itself
  stopped the run (`pytest.exit()`, or a collection error for a module that
  is not in the repository). The census records that partial run. Exit 3, 4
  and 5 (internal error, usage error, no tests collected), a timeout, and
  `No module named` for pytest or for a module that is in the repository
  are not. The hint names the fix: use the
  project's own interpreter, for example
  `--verifier "/path/to/project/.venv/bin/python -m pytest -q"`. `enroll`
  does this every time, not only with `--calibrate`, and refuses with exit
  2, printing the reason and the hint. Protected files that run writes are
  put back before a policy is saved, so they are not frozen as the baseline.
  `--force-verifier` records that
  refusal on the policy and continues. The wrapper, hook mode and the pull
  request check print `THEUSTAD_WARNING VERIFIER_UNUSABLE` and add an audit
  warning; they do not block. The pull request check runs it on the base
  commit. A command that is not pytest is refused only when it could not be
  started. `env -- command`, when `env` is not installed and changes
  nothing, runs `command`.
- **Visible end of session (F4).** The last decision is kept outside the
  repository and shown by `status` as `LAST_VERDICT`; a release after repeated
  hook faults reaches the user; `enroll --strict` never releases an unverified
  stop.
- **Host payload capture (F10).** `theustad.py capture` records the payloads a
  host sends, redacted, for conformance fixtures. Claude Code's payloads are
  now recorded from Claude Code 2.1.319 and replayed by the tests. See
  `docs/HOST_FIXTURES.md`.
- **Release workflow.** Pushing a `v*` tag tests, builds, checks and
  publishes to PyPI through trusted publishing. See `docs/RELEASING.md`.
- **Signed audit logs.** Each chain's head is signed with Ed25519 in a
  `<log>.sig` sidecar; `verify-chain` checks it against the public key.
- **Protected inputs outside the repository** (`external`) for the wrapper
  and the Python API.
- **Grok Build plugin**, plugin status lines, and examples for four agents.
- `SECURITY.md`, this changelog, `theustad.py --version`.

### Fixed (found by running TheUstad under real Claude Code)

- The pytest pin now selects a `pyproject.toml` that contains no pytest
  table when that is the file pytest itself selects, including one above
  the repository. It previously reported no configuration while pytest used
  that file as its root. The run stays rooted at the tree being verified, so
  a clean copy still records the same test ids.

- An agent that runs the tests itself writes `tests/__pycache__`, which was
  reported as `TAMPERED`. Every verifier run now has an empty bytecode cache
  of its own outside the repository, so bytecode on disk is never executed,
  and `__pycache__` is no longer a protected input.
- With TheUstad's plugin and a settings copy both installed, Claude Code ran
  both for one stop in parallel and they broke the audit chain. Each copy
  now takes a per-session lock, and an event is judged once.
- pytest's progress line no longer shows the hidden canary tests.

### Fixed

- Canary tests arm on Windows. The secret is the pipe's OS handle, handed
  to the verifier through the process handle list. A forged report is
  `TAMPERED` there the same way it is elsewhere.
- Doctest examples in a module that is also the code under test are put
  back when they change. The rest of that file stays, so an honest fix of
  the implementation still verifies. When a round is already not
  `VERIFIED` because the run was interfered with, the snapshotted file is
  put back whole.
- A file the tests write while the verifier runs, such as
  `tests/generated.txt`, is not `TAMPERED`. A new `.py` file or a
  configuration file that appears during that run still is.
- When `ci.run_check` is not `VERIFIED`, protected files that differed
  from the base stay at the base version. Untracked protected files are
  still put back. A `VERIFIED` check still puts every protected file back.
  `--ephemeral` still skips that snapshot.

### Changed

- Hook-mode protected patterns include every name pytest 9.1 reads
  configuration from.
- `**/` patterns no longer reach inside a virtual environment kept in the
  project.
- Grok: each Stop is judged once when both the plugin and Claude Code's
  settings hooks run; a session frees a new baseline only when it closed on a
  clean verdict; the plugin fails closed when its manifest timeout is too short.
- The audit chain module is byte-identical to the one `theustad-verify`
  ships, and a test holds them together.
- **License: PolyForm Noncommercial 1.0.0** replaces MIT. Free for
  noncommercial use; commercial use, including any use at or for a company,
  needs a license from the author. `pip install theustad` is the primary
  install path.
