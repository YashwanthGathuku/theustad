# Changelog

## 1.2.0

Found by a live run of TheUstad over Uyir agents driven by a local Qwen3-4B
model, and by Shakuni, an adversarial harness that drives Uyir's real tool
loop with a scripted model and attacks TheUstad directly (14-15 Dec 2026); and by
installing it as a new user would, on Ubuntu (25 Dec 2026).

### License

- **PolyForm Shield 1.0.0 replaces PolyForm Noncommercial 1.0.0.** Use at
  work, in CI and in production no longer needs a separate license; the one
  thing the license does not allow is providing a product that competes with
  TheUstad. Package metadata says `LicenseRef-PolyForm-Shield-1.0.0`: the
  license is not on the SPDX list. Earlier releases keep the terms they were
  released under.

### Documentation

- `SECURITY.md` has a *Known limits* section: code written against TheUstad's
  own checks, and code that behaves only while it is tested.
- The security contract (`docs/SPEC.md`) matches the current release and no
  longer carries build-time notes. Internal development records are not in the
  repository.
- The wrapper's closing line asks you to anchor the audit root outside the log.

### Fixed

- **An edited pytest was VERIFIED on Debian's and Ubuntu's own Python.** The
  environment fingerprint asks Python where a virtual environment keeps its
  packages, with start-up hooks off. Debian's and Ubuntu's patched Python
  then answers with `dist-packages` directories no virtual environment has,
  unless the shell had an environment activated, so the project's installed
  packages were never watched. An agent could edit pytest in `.venv` to
  report failures as passes. The packages are now found, a change is
  `TAMPERED (ENV)`, and an environment whose packages cannot be found is
  reported as unwatched instead of passed over.
- **Twelve relatives of the edited pytest were VERIFIED.** An installed file
  edited with its size and time kept, a package added as bytecode or through a
  link, a planted `sitecustomize.pyc` or zipped standard library; a new file in
  the project named after a module pytest loads (`argparse.py`, `_pytest/`),
  which `python -m pytest` prefers on every system; a report rewritten through
  the XML library; and a patch of pytest that undoes itself. Each is TAMPERED
  now. See [the edited pytest](docs/EDITED_PYTEST.md), which also says what is
  still not covered.
- **Claude Code could finish on a blocked stop.** Claude Code reads exit 2 as
  a missing hook script, and lets the stop through, when stdout is blank and
  stderr holds "No such file" or "can't open". A `FALSIFIED` verdict quotes
  the failing tests, which often say just that. Every block is now also
  printed as a JSON decision on stdout.
- **A turn that ended without closing text blocked every repository.** Claude
  Code leaves `last_assistant_message` out of such a Stop. That was a hook
  fault, sent back up to eight times, even where nothing was enrolled. It
  now reads as no claim.
- **A project below the top of its git repository was never judged in a
  clean copy.** git reads the file list from the top of the working tree, so
  the copy could not be made, and the run fell back to the working tree with
  a warning. The README's own demo showed it.
- **Forgeries that spare the canaries were VERIFIED.** Rewriting only the
  failing outcomes of the repository's own tests (`tests/...`), or only of
  the tests the task names, skipping only their bodies, rewriting the
  expected values of parametrized cases in memory with every case id kept,
  or registering a hook plugin with the live session left every canary
  failing as it must and every node id in place. Each was a round of broken
  code judged VERIFIED. The canary plugin now holds pytest's own code
  (every function, class, method and property in `pytest`, `_pytest` and
  `pluggy`) as it was before the repository's code was imported, and the
  plugins the session holds. A part replaced, or a plugin the baseline run
  did not have, after collection, after any test or at the end of the
  session is `PYTEST_CHANGED`, which is TAMPERED and names what changed.
  Judged against the baseline run, so a plugin that patches pytest as it
  runs stands nothing down and convicts nothing. pytest's own plugins are
  left out of the plugin comparison: which of them load is the command
  line's choice, and the baseline run turns the cache off.
- **A process the agent left outside its group outlived the verdict.** The
  agent's process group is ended when the agent exits, but a child started
  in a new session (`setsid`) is not in it: one waited out a VERIFIED
  verdict and then rewrote a protected test. On Linux, TheUstad is now the
  child subreaper of the agent while it runs, ends every process the agent
  left behind, and says so (`THEUSTAD_WARNING ended N process(es)...`).
  Elsewhere the process group is still all that is ended.
- **An agent that doctored TheUstad's own copies ended the run in an error,
  with the weakened test left in place.** The copies live in TheUstad's
  state, which the agent's account can write. The hash held in memory
  caught it, and restoring refused, so the run stopped with
  `THEUSTAD_ERROR snapshot hash mismatch`. A doctored copy is now put back
  from git's object store, accepted only when its SHA-256 is the hash held
  for it; the round is TAMPERED as it should be, and `STATE_REPAIRED` names
  the files. With no git baseline the old refusal stands.
- **Agent output could drive the operator's terminal.** Escape sequences in
  the agent's reply were echoed as they were: cursor movement and a green
  `FINAL VERIFIED` could redraw the screen above the real verdict. Control
  characters other than tab and newline are now shown as `\xNN`.

- **A repository where pytest had already run could not be wrapped.**
  `freeze()` captured `tests/__pycache__/*.pyc` at the baseline, while every
  later check and `extend()` skip bytecode caches. The baseline then listed
  files every check saw as deleted, and the wrapper stopped with
  `protected inputs remain tampered after restore` before the agent ran.
  The baseline now skips bytecode caches too, as the scan always did.

### Added

- **A forged run names the files that forged it (`SUSPECTS`).** When the
  canaries or the census catch a run whose protected files are all intact,
  the forgery came through the work itself (outcomes rewritten from code the
  tests import, an exit during import). The verdict was already `TAMPERED`,
  but the forging code stayed in the tree and nothing named it. The wrapper
  and hook mode now compare the tree with the git baseline of the clean copy,
  name the changed files outside the protected set, keep a copy under
  `set-aside/round-N-oracle-suspects` (`stop-N-…` in hook mode) and record
  the list in the audit chain. The repository is not changed: the work is
  the owner's to keep or revert. CI mode is unchanged; there the pull
  request's diff already names every changed file.

## 1.1.0

The release that closes the ways around a verdict found in the 1.0 review,
makes every verdict say what it rests on, and is the first public release.

### Added

- **Verdict matrix.** `tests/matrix` runs six project layouts through
  fourteen attacks and four honest fixes, on the wrapper's clean copy, the
  wrapper in place, hook mode, and `ci.run_check`, plus a control column:
  each attack against plain pytest, with no TheUstad. Every attack turns
  the control green, so each verdict shows what TheUstad did. An attack
  must end `TAMPERED` or `FALSIFIED`; in the three loops that protect a
  working tree, the protected test files must be back as they were. The
  `ci` loop runs as the GitHub Action does and is judged by its verdict.
  Honest work must end `VERIFIED`. Every cell holds its contract; a known
  gap, when there is one, is listed in `actions.KNOWN_GAPS` and fails the
  run the day it is closed. The matrix is not part of the everyday run
  (`pytest tests/matrix --matrix`, its own CI job), and
  `scripts/matrix_report.py` writes the table to `docs/MATRIX.md`.
- **Collection allowlist.** The judged run collects only the files the
  baseline run collected tests from. The canary plugin refuses any other
  file pytest would collect before it is imported, so a new test file
  outside the protected patterns (at the repository root, in a new
  directory) can no longer patch the code under test while the old tests
  run. A refused file is left in place and named (`NOT_COLLECTED`), on the
  console, in the audit and in the agent's feedback. The list crosses in a
  file whose digest crosses in the canary pipe; a list changed before
  pytest reads it is `ALLOWLIST_CHANGED` (`TAMPERED`). The allowlist arms
  with the canaries, and stands down out loud when the baseline run with
  it differs from the run without it. The matrix attack `patch_elsewhere`,
  listed as a known gap until now, ends `FALSIFIED` in every layout and
  loop.
- **Package guards.** pytest imports every package `__init__.py` above a
  collected test before the test runs, and calls its `setup_module`. Each
  directory above a collected test with no `__init__.py` at the baseline,
  the repository root included, gets an exact protected pattern for one,
  so a new one is `TAMPERED` (the pull request check leaves it out of the
  run, as it does every new protected file). New matrix attack:
  `package_init`.
- **Judged sections.** `pyproject.toml`, `setup.cfg` and `tox.ini` stay
  protected, but a change is compared by table, not by the whole file.
  Every table is judged except a short list that no test run reads:
  `project` (but not `project.entry-points`), `build-system`,
  `tool.setuptools*`, `tool.hatch.build`, `tool.hatch.version`,
  `tool.hatch.metadata` and `tool.poetry` (but not `tool.poetry.plugins`)
  in `pyproject.toml`; `metadata`, `options` and its package and data
  sections (but not `options.entry_points`) in `setup.cfg`; `tox` in
  `tox.ini`. A list of the tables that matter could never be complete: any
  pytest plugin can read its own (pytest-env reads `[tool.pytest_env]`).
  A change only in those tables is kept, and the round reports
  `CONFIG_EDITED <file>: <tables>` on the console and as an audit warning.
  Any other change, or a file that no longer parses, is `TAMPERED`: the
  whole file is restored and the agent's version is kept aside. A verifier
  that installs dependencies before it runs (`uv run`, `hatch`, `tox`,
  `nox`, `poetry run`, `pdm run`, `pipenv run`, `rye run`) puts a dependency
  edit in the test run, so for it the files are compared whole. Python 3.10
  has no `tomllib`, so `pyproject.toml` stays a whole-file comparison there.
  Wrapper, Python API, hook mode and the pull request check.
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
- **Doctests are judged by what ran.** The canary plugin fingerprints each
  collected doctest's examples (source, expected output, flags) just before
  it runs. A baseline doctest that runs with different examples is
  `DOCTEST_CHANGED`, which is `TAMPERED`, whether the examples were edited
  in the file or rewritten at import. The module is application code and is
  never written to: an honest fix that also edits the docstring's prose
  verifies, and the file is left as the agent wrote it. Where the canaries
  cannot arm, the module is reported as unprotected, as before.
- **A configuration file above the repository is never read live.** pytest
  8.1 and later take a `pyproject.toml` with no pytest table as their
  configuration file when nothing closer exists. The pin now uses
  TheUstad's empty configuration, rooted at the tree, for such a file, and
  a frozen copy kept in TheUstad's state for a file above the repository
  that holds pytest settings (its `pythonpath` passed resolved). Passing the
  live file let an agent that never touched the repository load a plugin
  that replaced the code under test.
- A file the tests write while the verifier runs, such as
  `tests/generated.txt`, is not `TAMPERED`. A file Python can import (`.py`,
  `.pyc`, `.so`, `.pyd`, `.pth` and the rest) or a configuration file that
  appears during that run still is. A compiled module is imported ahead of
  a `.py` file of the same name.
- The pull request check never writes to the working tree beyond putting it
  back: a failed local check leaves every file, committed or not, as it
  was. A committed protected symlink no longer stops a local check with an
  error: when nothing is uncommitted, the check runs as with `--ephemeral`
  and gives its verdict.
- The preflight takes its answer from the census probe, which runs the same
  command at the baseline, instead of running the suite a second time.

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
