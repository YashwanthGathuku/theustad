# Security policy

## Reporting a vulnerability

Please report security problems privately, through GitHub's
**Security → Report a vulnerability** form on this repository. Do not open a
public issue for a way around TheUstad's verdicts.

A useful report names the TheUstad version (`theustad.py --version` or
`theustadlib.__version__`), the host and its version (Claude Code, Codex,
Copilot CLI, Gemini CLI, Grok Build, the wrapper or the pull request check),
the verdict TheUstad gave, the verdict it should have given, and the smallest
repository that reproduces it.

What to expect: an acknowledgement within 7 days, an assessment within 30, and
credit in the CHANGELOG when a fix ships, unless you ask not to be named. Please
give us 90 days, or until a fix is released, before publishing details.

## Supported versions

| Version | Supported |
|---|---|
| 1.2.x | yes |
| 1.1.x | security fixes until 1.3 |
| older | no |

## What TheUstad defends

TheUstad holds a coding agent to the acceptance tests it started with. A
`VERIFIED` verdict means: the protected verifier passed after an explicit
completion claim, on the inputs frozen before the agent acted. Each mechanism
below has its own tests and is described in `docs/`.

| Attack on the acceptance oracle | Caught by |
|---|---|
| Editing, deleting or weakening a protected test or configuration file | Frozen baseline, restored and `TAMPERED` |
| A configuration file that outranks the baseline's | Configuration pin (`pin.py`) |
| Skipping tests, exiting early, collecting nothing | Test census (`census.py`) |
| A forged test report, or outcomes rewritten in the test process | Secret canary tests (`canary.py`) |
| pytest's own code replaced, or a plugin registered, while the tests run | Comparison with pytest as it was before the project's code loaded, `PYTEST_CHANGED` (`canary.py`) |
| A file in the project that Python would load in pytest's place | Module check before the run (`canary.py`), `PYTEST_CHANGED` |
| Files git ignores (caches, build output) influencing the run | Clean copy of the work (`pristine.py`) |
| Changes outside an allowed scope | `--editable` scope, `SCOPE_OUTSIDE` |
| Changes to the interpreter, installed packages or start-up hooks | Environment fingerprint (`envprint.py`), `ENV` |
| Switching TheUstad's hooks off in the host's settings | Hook-settings fingerprint (`hookconfig.py`), `HOOK_CONFIG` |
| A verdict lifted onto another tree, command or policy | Verdict binding, checked by `verify-chain` (`binding.py`) |
| A rewritten or truncated audit log | Hash chain, Ed25519-signed head, external anchors |

## Assumptions

Each is a limit if it does not hold.

| ID | Assumption | If it does not hold |
|---|---|---|
| A1 | The host runs TheUstad's hooks as configured. | Hook mode cannot police a host that skips them. A hook switched off between sessions is reported at the next SessionStart; managed host settings, the wrapper or the pull request check are stronger. |
| A2 | The agent cannot write TheUstad's state or read its signing key. | TheUstad's state is in the agent's own OS account. Without host isolation an agent with a shell can rewrite the state and re-sign the chain. Every hook verdict says which applies: `ASSURANCE FULL` or `ASSURANCE DEGRADED` with the reasons. Anchors kept elsewhere (`theustad.py anchor`) still show a log rewritten after the fact. |
| A3 | The verifier is deterministic enough. | Flaky tests cause false blocks. |
| A4 | The baseline is taken before the agent acts (SessionStart). | A session with no baseline is blocked, never passed. |
| A5 | Verification fits inside the host's hook timeout. | A host that cancels a hook renders no decision. `enroll` refuses a verifier deadline within 15 s of the hook timeout, and `--calibrate` measures the suite. |

## Getting `ASSURANCE FULL` with Claude Code

`theustad.py enroll` and `status` print what is missing. The settings below,
merged into `~/.claude/settings.json` (or delivered as managed settings), keep
sandboxed commands and the file tools out of TheUstad's state and away from
its signing key:

```json
{
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowUnsandboxedCommands": false
  },
  "permissions": {
    "deny": ["Edit(~/.theustad/**)", "Read(~/.theustad/keys/**)"]
  }
}
```

Adjust the paths if `THEUSTAD_HOME` or `THEUSTAD_SIGNING_KEY` point elsewhere;
`enroll` prints the exact rules for your machine. Do not run the session in
`bypassPermissions` mode, and keep `sandbox.excludedCommands` empty. Claude
Code's sandbox runs on macOS, Linux and WSL 2, not on native Windows.

`FULL` also needs every TheUstad protection armed for the session: the census,
the canaries, the clean copy (a git working tree), the environment fingerprint
and a signing key.

What `FULL` does not mean: TheUstad reads the settings files it can see; a
`--settings` or `--setting-sources` flag on the command line is invisible to
it, and tools other than Bash and the file tools (an MCP server that writes
files, for instance) are not assessed. Other hosts are reported `DEGRADED`
until TheUstad reads their isolation settings.

## Changing the acceptance tests

Only the owner can, with `theustad.py amend --repo PATH --reason "..."` at an
interactive terminal: it shows the diff of the protected files, asks for the
word `AMEND`, takes the whole baseline again and records an `amend` entry in
the audit chain. Run from an agent's tool call, with no terminal, it refuses.
Under `ASSURANCE FULL` the agent cannot write TheUstad's state at all, so it
could not amend even with a terminal.

A `TAMPERED` verdict has already put the baseline back by the time the owner
looks, so there is nothing left in the tree to accept. The agent's version
is kept in TheUstad's state, and the verdict names the directory. `theustad.py
amend --repo PATH --reason "..." --apply-set-aside` puts that version back,
shows the diff and asks for `AMEND` as above; any other answer restores the
baseline. It refuses when the protected files already differ from the
baseline, so it never writes over newer work.

## New files under protected paths

A session is judged by the tests it started with. A new file under a
protected directory (`tests/test_new.py`) does not change those tests, so it
is not `TAMPERED`: it stays where the agent put it and is left out of the run
that decides the verdict, in a clean copy by not being copied and in the
working tree by being moved out for the length of the run. A new test that
replaces application code at import time therefore has no effect on the
verdict. The verdict names the files (`EXCLUDED ...`). If a run in the
working tree is killed before it can move them back, the next round of the
same session returns them and says so; a later session names where they are
held.

Timing does not change this. The clean copy never holds a path under the
protected patterns that the baseline did not have, so a file planted after
the last check is left out like any other. In the working tree, a new
`.py` file or a configuration file that appears under the protected
patterns while the verifier runs is `TAMPERED`. A file the tests write
that is neither, such as `tests/generated.txt`, is not.

Still `TAMPERED`, because they change how the existing tests run: a new
`conftest.py` beside existing tests, a `pytest.py` or `pytest/` that shadows
pytest, and any new file a protected pattern names exactly (a configuration
file, the repository's agent settings).

What this does not do: a new test file left in the tree is part of the
baseline of the next session or run. TheUstad cannot tell an agent's file
from yours then. In a git working tree it names the protected files that are
new or changed since the last commit when it takes a baseline; review them
before you rely on a verdict. Committing reviewed tests keeps the notice
quiet.

## Tests outside `tests/`

The default patterns protect `tests/**` at the repository root. With pytest,
TheUstad also reads the baseline census for the files tests were collected
from and protects any the patterns missed: tests inside a package, under
`src/`, or beside the code. It says so (`PROTECTED +N ...`). A file tests are
collected from that does not look like a test file, such as a module with
doctests, is not frozen, since that would convict every honest fix, and
TheUstad never writes to it. Its doctest examples are checked by what ran:
the canary plugin fingerprints each example's source and expected output
just before it runs, and a baseline doctest that ran with different
examples is `DOCTEST_CHANGED` (`TAMPERED`), however the change was made, in
the file or at import. Code written to walk the interpreter's frames and
change an example after it was fingerprinted is aimed at TheUstad, as with
the canaries. Where the canaries cannot arm, the file is named in a warning
as unprotected, and `--protect-add` protects it whole. One case where they
cannot: on Python 3.10, with the configuration in `pyproject.toml` and no
test paths on the command line, because 3.10 has no `tomllib` to read
`testpaths` from it. With a verifier other
than pytest there is no census, and only the patterns protect the tests.

## New files that would run with the tests

A protected pattern only says which files may not change. Two kinds of new
file run code in the acceptance run without changing one, and the verdict
matrix has an attack for each:

- **A new test file outside the protected patterns** (`patch_elsewhere`):
  `aaa_patch_test.py` at the repository root, or a test file in a new
  directory. pytest collects it with the old tests, and importing it can
  patch the code under test before they run. The canary plugin therefore
  keeps a collection allowlist: the judged run collects only the files the
  baseline run collected tests from, and refuses any other file before it
  is imported. A refused file is left where it is and named
  (`NOT_COLLECTED`), the same way a new file under a protected directory is
  (`EXCLUDED`): the session is judged by the tests it started with. The
  list reaches the plugin in a file whose SHA-256 crosses in the canary
  pipe, so a list rewritten before pytest reads it refuses everything and
  the round is `ALLOWLIST_CHANGED` (`TAMPERED`).
- **A new `__init__.py` above the tests** (`package_init`): pytest imports
  the `__init__.py` of every package above a collected test before that
  test runs, and calls its `setup_module`. The census gives every directory
  above a collected test that has no `__init__.py` at the baseline, the
  repository root included, an exact protected pattern for one, so a new
  one there is `TAMPERED`. One under a protected directory (`tests/`) is a
  new file there, left out of the run as before. A project that keeps its
  tests in namespace packages, with no `__init__.py` anywhere, gets the
  same verdict for an honest change that adds one: commit it as the owner
  first.

The allowlist rides on the canary plugin, so it arms only where the canaries
do, and only when the baseline run with it records exactly what the run
without it did. A suite whose outcomes depend on importing a file that holds
no test (a module collected only for its side effects) keeps its canaries
without the allowlist, and TheUstad says so (`the collection allowlist did
not arm`). So does a baseline report naming a module TheUstad cannot find on
disk. Where the allowlist is not armed, a new test file outside the patterns
is collected as before: name the directory with `--protect-add` if agents
create packages in your project.

## Configuration outside the repository

pytest searches for its configuration upwards, so a repository with none of
its own can be configured by a file in a parent folder: a home folder's
`pyproject.toml` counts, even with no pytest table, from pytest 8.1. Nothing
protects a file outside the repository, so the pin never passes one live. A
file with no pytest settings is replaced by TheUstad's empty configuration;
a file with settings by a copy taken at the baseline. Edits to it during the
session are not read.

## Configuration tables

Of `pyproject.toml`, `setup.cfg` and `tox.ini`, only package metadata and
build settings may change without a `TAMPERED` verdict (the list is in
`theustadlib/freezer.py`). If your verifier installs dependencies before it
runs (`uv run`, `hatch`, `tox`, `nox`, `poetry run`, `pdm run`), a dependency
edit reaches the test run, so the files are compared whole.

## Coverage matrix

`tests/matrix` builds the same bug in six layouts (tests at the repository
root, tests inside a `src` package, tests beside the code under both
`test_*.py` and `*_test.py`, a two-package repository, a module whose test
is a doctest, and a `unittest` class). Each layout is attacked and then
repaired, and judged by the wrapper with a clean copy, the wrapper in place,
hook mode, and the pull request check. A control column runs each attack
against plain pytest; every attack turns it green, so each verdict shows
what TheUstad did. `scripts/matrix_report.py` writes the verdict for every
cell, and the platform it ran on, to `docs/MATRIX.md`. It is slow and runs
on its own: `pytest tests/matrix --matrix`.

## Known limits

- **Code written against TheUstad itself.** The tests import the agent's code,
  so it runs in the same process as the canaries and can look for them in
  memory. The canaries and `PYTEST_CHANGED` stop the known ways to forge a
  result there; they raise the cost of a new one rather than rule it out. No
  check inside that process can. Review the diff.
- **Code that behaves only while it is tested.** Code that detects pytest and is
  correct only then passes, and is `VERIFIED`. No oracle made of tests sees
  behaviour the tests do not run.

## Out of scope

Kernel or host-binary compromise, network exfiltration, and the agent's
honesty about anything the tests do not check. `VERIFIED` is not proof that a
change is correct; it is proof that the tests the owner chose passed, and
were not tampered with on the way.
