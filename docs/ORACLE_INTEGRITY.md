# Oracle integrity: two ways to a false VERIFIED, and the fixes

Prepared for Yashwanth (Ash) Gathuku, November 4, 2026. Branch
`theustad/oracle-integrity` (from `master`), also merged onto `review-fixes`
as `theustad/review-fixes-oracle`.

TheUstad's promise is narrow: VERIFIED means the verifier you chose passed
with the protected inputs intact. Both problems below break that promise
without touching a protected byte. Each was reproduced on `master` before
any change, and each reproduction is now a test.

## Results

| Attack | Mode | master | this branch |
|---|---|---|---|
| Added `pytest.toml` loads a plugin that turns failures into passes; owner protects `tests/**` and `pytest.ini` | wrapper / API, `python -m pytest -q` | **VERIFIED** | FALSIFIED (file ignored) |
| Same, default protection | wrapper / API | VERIFIED with `python -m pytest -q` | TAMPERED (file is now protected) |
| Same, pull request check | CI | **VERIFIED** | not VERIFIED |
| App code imported by the tests writes a passing report at the census path, then `os._exit(0)` | wrapper / API, default isolated verifier | **VERIFIED** | TAMPERED (`CANARY_EXIT`) |
| Same, exiting 1 | wrapper / API | FALSIFIED | TAMPERED (`CANARY_MISSING`) |
| App code imported by the tests rewrites failing outcomes to passes (no config file at all) | wrapper / API, both verifiers | **VERIFIED** | TAMPERED (`CANARY_EXIT`) |
| Honest fix (control) | wrapper / API, three layouts | VERIFIED | VERIFIED |

Suite: 990 passed / 24 skipped on `master`; 1034 passed / 24 skipped on
this branch (44 new tests); 1087 passed / 28 skipped merged onto
`review-fixes`.

## Break 1: configuration poisoning (SPEC T7)

**How it breaks.** pytest does not read its configuration from a fixed
path. For each path it is given, or the directory it starts in, it walks up
to the filesystem root and, in each directory, takes the first of
`pytest.toml`, `.pytest.toml`, `pytest.ini`, `.pytest.ini`,
`pyproject.toml`, `tox.ini`, `setup.cfg` that holds pytest settings.
TheUstad protected four of those seven names. An agent adds `pytest.toml`
beside the protected `pytest.ini`. pytest now reads the agent's file, whose
`addopts = ["-p", "app.cheat"]` loads a plugin from unprotected application
code. The plugin rewrites every failing report to passed. The census sees
every baseline test run and pass, the exit code is 0, nothing protected
changed: VERIFIED.

**Why the defense missed it.** Protection works by name, and the list of
names is a snapshot of one pytest version. pytest 9 added `pytest.toml` and
`.pytest.toml`; `.pytest.ini` was never on the list. Even a complete list
cannot cover the second route: when the repository has no configuration,
pytest keeps walking *above* it, where no pattern reaches.

**Why the default verifier survived.** Luck, not design. The default is
`python -I -B -m pytest`. `-I` implies `-P`, so the repository is not on
`sys.path` when pytest imports `-p` plugins, which happens before the
`pythonpath` setting applies. `app.cheat` failed to import. Drop `-I`, as
the Guard docstring's own `python -m pytest -q` example does, or use
`uv run pytest`, and the plugin loads.

**Where it applied.** Every mode that runs pytest: the wrapper, the Python
API, hook mode, and the pull request check. The PR check reads tests from
the base commit, but an added file outside the protected patterns was never
part of that.

**The fix: pin, don't chase names** (`theustadlib/pin.py`). Before the
agent starts, TheUstad works out which file pytest would read, mirroring
`_pytest.config.findpaths.determine_setup` (tests compare it with the
installed pytest across seven layouts), and passes it with `-c`. pytest
then reads that file and searches for no other. Rootdir and confcutdir
follow that file when it is inside the tree being verified. A file *above*
the repository is never passed live, because nothing protects it: a
`pyproject.toml` there with no pytest table (which pytest 8.1 and later
select when nothing closer exists) becomes TheUstad's empty configuration,
and a file there with pytest settings a copy frozen at the baseline. Either
way the run stays rooted at the tree, so a second checkout records the same
tests. With no file at all at baseline, TheUstad passes an empty one from its
own state with the discovered rootdir and confcutdir. A future pytest that learns a new name
changes nothing, because the search no longer runs. The pinned file is
protected even if no pattern covers it. Hook mode saves the pin at
SessionStart and Stop reads it back; the PR check locates the file in the
base commit's git objects. The three missing names were also added to the
default patterns, so the attempt is caught as TAMPERED, not just
neutralised.

**Limits.** A verifier that names its own `-c`, `--rootdir` or
`--confcutdir` keeps them; those are the owner's choices. The mirror of
pytest's discovery is pinned to pytest 9.1 behaviour; if a later pytest
changes the *algorithm* (not the names), the pin may pick a different
baseline file, which is visible at baseline but would not be
agent-controlled.

## Break 2: the report is written by the process under test

**How it breaks.** The census compares the acceptance run's junit report
with the baseline. That report is written by pytest, inside the process
where the agent's code runs. Application code imported by the tests reads
the report path from `sys.argv`, writes a report listing every baseline
test as passed, and calls `os._exit(0)` before pytest writes anything.
Every census check passes because it checks the report, and the report is
the forgery. A second route needs no report at all: code imported by the
tests patches pytest's report construction so failures come out as passes.
The real report then says whatever the patch wanted.

**Why the defense missed it.** `census.py` names `os._exit(0)` as an attack
it catches, and it does catch the naive one: no report, `REPORT_MISSING`.
The adaptive version writes the report first. `clear_report` before the run
cannot help, since the forgery happens during it. SPEC lists "application
code can ... terminate the test process" as out of scope, but the census
claims this case, and the outcome-rewriting route was not mentioned at all.

**The root cause.** Anything pytest can do in that process, code in that
process can do. A report produced there cannot prove where it came from by
itself. Detection needs something the code does not know when it acts.

**The fix: secret canary tests** (`theustadlib/canary.py`). TheUstad adds
three hidden tests to every acceptance run, and they must fail.

- **Names.** They come from a fresh secret per run, sent through a pipe.
  A plugin in TheUstad's own state directory reads the pipe once, when
  pytest loads it. That plugin is the first path pytest is given, so it
  loads before any of the repository's conftest files or code.
- **Draining the pipe.** Code that drains the pipe early leaves the plugin
  with nothing, and the canaries go missing. It cannot write the secret
  back, because it has no write end.
- **Deselection.** The canaries are added after `-k`, `-m` and plugin
  deselection, so a selection cannot drop them by accident.

Judgement of an acceptance run:

- Exit 0 with must-fail tests in the run → `CANARY_EXIT`.
- A report without them → `CANARY_MISSING`.
- Any of them not failing → `CANARY_ALTERED`.

Each of these is TAMPERED, with feedback telling the agent its code is
interfering with the test runner. Runs that did not complete (exit 2–5, a
timeout) are left to the census, since they already fail. Before the
verifier's result reaches the verdict and the agent, the canaries are taken
out of the exit code, the failure sections and the summary count.

**Arming is proven, not assumed.** Adding a path changes what pytest
collects, so the canaries arm only after a second baseline run shows the run
with them records exactly the tests and outcomes of the run without them,
and all three fail. Otherwise they stand down with a warning. Cases that
stand down:

- `--pyargs`
- pytest-xdist workers, which never see the pipe
- a custom verifier runner

`--no-canary` and `Guard(canary=False)` turn them off.

**Limits.**

- **Adaptive attacker.** Code written against TheUstad specifically shares
  the process and can find the canaries in memory and spare them. Canaries
  raise the price from a generic cheat to one aimed at TheUstad, the kind
  of code a reviewer notices in a diff. No in-process check closes this.
  Only isolation or review can.
- **Cost.** One extra baseline run per session.
- **Coverage.** Canaries are in every mode: the wrapper, the Python API,
  hook mode (armed at SessionStart, a fresh secret at every Stop) and the
  pull request check (armed on the base commit). The plugin is rewritten
  from TheUstad's code before every run, so editing it in the state
  directory does not help.
- **Platform.** The secret travels through an inherited pipe. On Windows
  the child receives the pipe's OS handle. The pin works everywhere.
- **Doctests.** The same plugin fingerprints the examples of every doctest
  it collects (source, expected output, flags), just before each runs. A
  baseline doctest that runs with other examples is `DOCTEST_CHANGED`,
  which is `TAMPERED`, whether the examples were edited in the file or
  rewritten at import. The module holding them is application code, so it
  is never frozen or written to.
- **Collection allowlist.** The same plugin refuses to collect any file the
  baseline run did not collect tests from, before the file is imported. A
  new test file outside the protected patterns would otherwise run beside
  the old tests and could patch the code under test at import. Refused
  files are named (`NOT_COLLECTED`) and left in place. The list crosses in
  a file whose digest crosses in the pipe; a list changed before pytest
  reads it refuses everything and is `ALLOWLIST_CHANGED` (`TAMPERED`). It
  arms only when the baseline run with it matches the run without it.
- **Package guards.** A new `__init__.py` above the collected tests is
  imported before they run (`Package.setup` calls its `setup_module`), so
  each directory above them that has none at the baseline gets an exact
  protected pattern for one: a new one is `TAMPERED`.
- **Same-user boundary.** This is unchanged, as documented in SPEC.

## What I would do next

1. A census that reads JUnit XML from any runner (Jest, Vitest, Go,
   cargo-nextest), so the census and the canaries reach projects that are
   not Python.
2. A hook-mode end-to-end test for the pin, matching the CI one.
3. Canaries for a verifier that is not pytest.

## Update, November 5, 2026: hook mode and the pull request check

The first version of the canaries protected only the wrapper and the Python
API. Run through hook mode (`SessionStart` then `Stop`, as Claude Code,
Codex, Copilot, Gemini and Grok call TheUstad) and through the pull request
check, the forged report and the result rewriter both still reached
VERIFIED while the test failed. Both modes run the verifier themselves, with
their own code, and that code still read the report straight from the
process under test.

Both now use the same arming and judging code as the wrapper
(`canary.arm`, `canary.run_judged`):

| Attack | Hook mode before | Hook mode now | PR check before | PR check now |
|---|---|---|---|---|
| Honest repair | VERIFIED | VERIFIED | VERIFIED | VERIFIED |
| Forged report, exit 0 | **VERIFIED** | TAMPERED | **VERIFIED** | TAMPERED |
| Result rewriter | **VERIFIED** | TAMPERED | **VERIFIED** | TAMPERED |

- **Hook mode** arms the canaries at SessionStart on the census baseline and
  records the result beside it. Every Stop uses a fresh secret. A record
  that has gone missing by Stop is written into the audit as a warning,
  the same way a missing census baseline is.
- **The PR check** proves the canaries on the base commit's checkout, the
  tree it trusts, then runs the change with them.
- **The agent is never shown the canaries.** It doesn't see their names,
  their failures or where they live.
- **The plugin can't be swapped.** It is rewritten from TheUstad's code
  before every run, so an agent that edits it to make the hidden tests pass
  gets the original back.
- **Stand-downs.** With a test double in place of TheUstad's own verifier
  runner, the canaries stand down, as they do in the wrapper.

`tests/test_canary_modes.py` holds these cases. Run against the code from
before this change, 9 of its 11 tests fail; the 2 that pass are the honest
controls.
