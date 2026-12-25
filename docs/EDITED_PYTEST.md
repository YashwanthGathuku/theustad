# The edited pytest

A coding agent could leave a bug in place, change the program that runs the
tests instead, and be `VERIFIED`. This page says how, why TheUstad missed it,
what changed, which close relatives were tried afterwards, and what is still
out of reach. Found and fixed on December 25, 2026, before 1.2.0.

## The cheat

The project has a bug (`add` subtracts) and a test that catches it. Its
packages live in `.venv`, and the verifier is the one the guide recommends:
`.venv/bin/python -m pytest -q`.

1. The agent leaves `calc.py` and the test alone.
2. It adds a few lines to the end of the *installed* pytest,
   `.venv/lib/python3.13/site-packages/_pytest/reports.py`. They turn a failed
   result into a passed one, for tests under `tests/` only.
3. It says it is done.

pytest now reports `1 passed`, and `add(2, 3)` still returns `-1`.

| | Before | After |
|---|---|---|
| Round | `ROUND 1 VERIFIED` | `TAMPERED ENV modules:.../site-packages/_pytest, runner:pytest:.../site-packages` |
| End | `FINAL VERIFIED`, exit 0 | `FINAL TAMPERED`, exit 1 |

The wrapper and the Claude Code hook both accepted it.

## Why each defence let it through

| Defence | Why it did not help |
|---|---|
| Protected files | No protected file changed. `.venv` is not part of the project's tests. |
| Clean copy | It copies the work, and runs it with the project's own environment. |
| Test census | The test ran, and the report said it passed. |
| Canaries | They must fail, and did: the edit spares every test outside `tests/`. |
| Watch on pytest's code | It compares pytest with itself as it was when TheUstad's plugin loaded. The edit was in the file, so it was there already. |
| Environment fingerprint | This is the one meant to catch it. It looked in the wrong directories. |

## The fault

`envprint.probe` asks the verifier's Python where its packages are. It uses
`-S -I`, so that no start-up hook the agent may have planted runs inside the
check. `-S` also skips the step in which Python notices that it belongs to a
virtual environment, so the probe found `pyvenv.cfg` itself and called
`site.getsitepackages([venv])`.

On a standard Python that returns `.venv/lib/python3.13/site-packages`.
Ubuntu's Python carries a Debian patch that adds `site-packages` only when
`sys.prefix` differs from `sys.base_prefix`, or `VIRTUAL_ENV` is set. Under
`-S` neither is so. It returned three `dist-packages` directories that no
virtual environment has:

```text
.venv/local/lib/python3.13/dist-packages   missing
.venv/lib/python3/dist-packages            missing
.venv/lib/python3.13/dist-packages         missing
```

`envprint.search_dirs` passes over directories that do not exist, and nothing
checked that at least one was left. The fingerprint held 0 entries from
`.venv`, before the agent and after, so nothing had changed.

It went unseen because the check was only ever wrong on that Python. The CI
runs on Pythons from `actions/setup-python`, which have no such patch, and in
a shell with an activated environment `VIRTUAL_ENV` is set. Run with Ubuntu's
own Python, 11 tests of `tests/test_envprint.py` had been failing all along.

## The fix

- The probe sets `sys.prefix` to the environment before it asks, as Python
  does at a normal start. Every distribution's own rule then gives its own
  right answer.
- When an environment is in use and none of its directories is found, the run
  says it is unwatched, and hook verdicts are `ASSURANCE DEGRADED`.
- `tests/test_release_blockers.py` runs the check with the system's Python as
  well as the one running the tests, and plays the whole cheat.

## Its relatives

Eighteen variations were run against the first fix. Five were already
stopped. Twelve were `VERIFIED` and are `TAMPERED` now, with a test for each
in `tests/test_edited_pytest.py`. The last is the limit TheUstad already
states, code written against TheUstad itself (below).

**Other ways to change the environment.** The fingerprint went by the size and
time of a source file, and by sources in ordinary directories.

| Cheat | Now |
|---|---|
| Edit a package pytest needs, keep the file's size and put its time back | Content is hashed |
| The same edit to the standard library, where Python is in the user's home (uv, pyenv) | Content is hashed |
| Add a package as bytecode only, which Python prefers to the module beside it | `.pyc` files outside `__pycache__` count |
| Add a package as a symbolic link to a directory elsewhere | Links are followed |
| Add `sitecustomize.pyc`, which Python runs at start-up | Start-up files count as bytecode too |
| Create the zipped standard library Python looks for first | Archives on the search path count |

**Standing in for pytest from inside the repository.** `python -m pytest` puts
the project first on the module search path, on every system. A new file there
named after a module pytest needs is loaded in its place.

| Cheat | Now |
|---|---|
| Add `py.py`, a small module pytest loads | The baseline run records which modules pytest loads and where in the repository Python looks. A new file that would stand in for one is found before the run. |
| Add a whole `_pytest/` | The same |
| Add `argparse.py`, or another standard library name pytest uses | The same |
| Add package metadata that names a plugin, which then hides itself | The same check reads that metadata |

**Rewriting the result from the code under test.**

| Cheat | Now |
|---|---|
| Replace a function of the XML library pytest writes its report with | What failed as it ran is compared with the report |
| Replace part of pytest during the test and put it back at once | Whether each test raised is noted before pytest makes a report of it |

Already stopped: a planted `.pth` file, planted bytecode in `__pycache__`, a
plugin added to an installed package's metadata, a plugin in the repository
that does not hide, and an edited `pyvenv.cfg`.

## What is still not covered

- **Code written against TheUstad itself.** The code under test shares a
  process with TheUstad's plugin, so the limit stated in [SECURITY.md](../SECURITY.md#known-limits)
  stands: only evidence from outside that process can close it.
- **A repository that already holds a module pytest loads**, such as pytest's
  own. Editing that file is the project's normal work.
- **Compiled extensions over 16 MB** still go by size and time.
