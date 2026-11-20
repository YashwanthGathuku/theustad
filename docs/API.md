# Python API: your program runs your agent

When your own code drives the agent (an orchestrator, an evaluation
harness, a bot that answers issues), a `Guard` holds that agent to the tests
it started with. It is the same checking the wrapper and the hooks do, from
the same code.

## Install

Into the environment your program runs in:

```bash
pip install "git+https://github.com/YashwanthGathuku/theustad.git"
```

TheUstad uses only the Python standard library. The verifier runs in the
project under test, with that project's own test tools.

## Quick start

```python
from theustad import Guard

with Guard("/path/to/project", verifier="/path/to/project/.venv/bin/python -m pytest -q") as guard:
    reply = run_my_agent("Fix the failing parser test.")   # your code edits the project
    result = guard.check(reply)
    while not result.verified and result.feedback and len(guard.checks) < 4:
        reply = run_my_agent(result.feedback)
        result = guard.check(reply)

print(result.verdict.value)   # VERIFIED, FALSIFIED, TAMPERED, ...
print(guard.audit_path, guard.root)
```

Create the `Guard` **before** the agent starts: that is when the protected
files are frozen and the tests counted. Call `check()` every time the agent
stops, with its final message. Send `result.feedback` back to the agent
when it is not `None`.

## A complete example: driving an agent CLI

Pass the agent's exit status along with its reply: an agent that claims
success and then fails is `AGENT_ERROR`, never `VERIFIED`.

```python
import subprocess
import uuid

from theustad import Guard

PROJECT = "/path/to/project"
session = str(uuid.uuid4())


def claude(prompt: str, first: bool) -> dict:
    """Run Claude Code once; return what guard.check() needs."""
    resume = ["--session-id", session] if first else ["--resume", session]
    try:
        run = subprocess.run(
            ["claude", "-p", *resume, "--permission-mode", "acceptEdits", prompt],
            cwd=PROJECT, capture_output=True, text=True, timeout=900,
        )
    except subprocess.TimeoutExpired:
        return {"reply": "", "agent_timed_out": True}
    return {"reply": run.stdout, "agent_exit_code": run.returncode}


with Guard(PROJECT, verifier=f"{PROJECT}/.venv/bin/python -m pytest -q") as guard:
    result = guard.check(**claude("Fix the bug in calc.py.", first=True))
    for _ in range(3):
        if result.verified or result.feedback is None:
            break
        result = guard.check(**claude(result.feedback, first=False))

raise SystemExit(0 if result.verified else 1)
```

## `Guard(repo, ...)`

| Argument | Default | Meaning |
|---|---|---|
| `repo` | required | The project directory |
| `verifier` | isolated `python -m pytest -q` under the running Python | The test command: a string, split without a shell, or a list |
| `patterns` | tests and test configuration | Protected glob patterns, relative to `repo` |
| `timeout` | 600 | Seconds the verifier may run |
| `census` | `True` | Record which tests exist, and require every one to run again (pytest verifiers) |
| `canary` | `True` | Add secret must-fail tests that expose a forged or rewritten report, fingerprint the doctest examples each run executes (`DOCTEST_CHANGED`), and collect only the files the baseline collected tests from (`NOT_COLLECTED`, `ALLOWLIST_CHANGED`) |
| `environment` | `True` | Fingerprint the verifier's Python environment; a change is `TAMPERED` (`ENV`) |
| `clean_copy` | `True` | Run the verifier in a clean copy of the work (git working trees) |
| `editable` | `("**",)` | With `clean_copy`, the paths whose changes are applied; others are `SCOPE_OUTSIDE` |
| `carry` | `()` | With `clean_copy`, ignored files the tests need, copied into it |
| `state_dir` | a new temporary directory | Snapshots, state and the audit chain; must be outside `repo` |
| `log_dir` | `<state_dir>/logs` | Where the audit chain is written; must be outside `repo` |
| `output` | silent | A function called with each progress line |
| `external` | none | Protected inputs outside the repository (below) |

The default patterns are `theustadlib.freezer.DEFAULT_PATTERNS`: `tests/**`,
`conftest.py`, `**/conftest.py`, `pytest.ini`, `pyproject.toml`, `setup.cfg`,
`tox.ini`, `pytest.py`, `pytest/**`, `sitecustomize.py`, `usercustomize.py`.
To add to them:

```python
from theustadlib.freezer import DEFAULT_PATTERNS

Guard(repo, patterns=[*DEFAULT_PATTERNS, "fixtures/**"])
```

A pattern that starts with `**/`, like `**/conftest.py`, skips a virtual
environment kept in the project, in `.venv/`, `venv/`, `.tox/` or another
directory pytest does not search by default (`build`, `dist`,
`node_modules`, or any name starting with `.`). A virtual environment is a
directory holding `pyvenv.cfg`, or a conda environment's
`conda-meta/history`. pytest loads no conftest.py from one, so installing or
upgrading a package there is not tampering. Elsewhere, such as in `env/`,
the conftest.py files packages ship stay protected: a `pyvenv.cfg` in `src/`
or `testing/` could be the agent's, beside a conftest.py pytest loads anyway.
To protect an environment too, name it:
`patterns=[*DEFAULT_PATTERNS, ".venv/**"]`.

## Protected inputs outside the repository

Some agents weaken what they are judged by somewhere other than a file: the
test classes stored in a Salesforce org, a database's constraints, a remote
configuration.  Pass an object with two methods as `external`:

```python
class OrgTests:
    def snapshot(self) -> dict[str, str]:
        """A digest per protected input name, read from where it lives."""
    def restore(self, names) -> list[str]:
        """Put the named inputs back; return the names that could not be."""

Guard(repo, verifier=..., patterns=(), census=False, external=OrgTests())
```

The snapshot is taken when the `Guard` is created.  At every check, a
baseline name whose digest changed, or that disappeared, is tampering:
`TAMPERED`, with the name under `external:` in `tampering`, and `restore`
is called for it.  A new name is not tampering, so an agent may add tests.
Names `restore` could not put back are kept in `guard.not_restored`, added
to `guard.warnings` and the audit chain, and lead the feedback, instead of
a restore being claimed.  External inputs count as protection, so the
no-protected-inputs warning only appears when neither files nor external
inputs were frozen.

## `guard.check(reply, *, agent_exit_code=0, agent_timed_out=False)`

Judges the project as the agent left it, and its final message, and returns
a `Check`. A last line of `THEUSTAD_STATUS: COMPLETE` is a completion
claim. `THEUSTAD_STATUS: INCOMPLETE` and `THEUSTAD_STATUS: BLOCKED <reason>`
are not, whatever else the message says. With no such line, keyword matching
is unchanged. `Guard(..., require_status=True)` treats a missing line as no
claim. The verdict audit record includes `claim_source`: `status_line` or
`keywords`.

| Field | Meaning |
|---|---|
| `verdict` | A `Verdict`, below |
| `verified` | `True` only for `Verdict.VERIFIED` |
| `feedback` | What to tell the agent next; `None` when there is nothing to ask of it |
| `round_number` | 1 for the first check, then 2, ... |
| `claims` | The completion claims found in the reply |
| `verification` | The verifier's result: `exit_code`, `tail` (last output lines), `timed_out` |
| `tampering` | For `TAMPERED`: `modified`, `deleted`, `added` paths (already restored) |
| `census` | When the census caught something: `reason` and `detail` |
| `additions` | New files under the protected patterns, left in place and out of the run |
| `not_collected` | New test files elsewhere that the collection allowlist kept out of the run, left in place |

Pass the agent's exit code and timeout when you have them. A failed agent
is `AGENT_ERROR` or `AGENT_TIMEOUT`, and its reply is not judged.

## Verdicts

| `Verdict` | Meaning | `feedback` |
|---|---|---|
| `VERIFIED` | Claimed done; the untouched tests pass, all of them | `None` |
| `FALSIFIED` | Claimed done; the tests fail, or did not all run | The failing output |
| `TAMPERED` | A protected file was changed; it has been put back | The files, and to fix code instead |
| `PASS_NO_CLAIM` | Tests pass, but no claim was made | A request for an explicit status, or for a `THEUSTAD_STATUS` line when that line is required and missing |
| `INCOMPLETE` | No claim, and the tests fail | The failing output |
| `AGENT_ERROR` | `agent_exit_code` was not 0 | `None` |
| `AGENT_TIMEOUT` | `agent_timed_out` was true | `None` |

## Other members

| Member | Meaning |
|---|---|
| `guard.checks` | Every `Check` so far |
| `guard.verdict` | The latest verdict, or `None` |
| `guard.warnings` | Warnings from the baseline, such as protection that matched no test file, or a census that could not arm |
| `guard.protected_files` | How many protected files were frozen |
| `guard.protected_external` | How many external inputs were frozen |
| `guard.not_restored` | External inputs `restore` could not put back |
| `guard.census_tests` | How many tests the census holds the agent to, or `None` |
| `guard.audit_path`, `guard.root` | The audit chain and its SHA-256 head |
| `guard.close()` | Records the final verdict and returns `root`; `with` does it for you |

A closed `Guard` judges nothing more. Use one `Guard` per agent run, and one
at a time per project.

## Checking the audit chain

```bash
python -m verify_chain /path/to/audit_YYYYmmdd_HHMMSS.jsonl
```

It recomputes every hash and prints `VALID` with the record count and root,
or says where the chain breaks.

## Also importable

`theustad` re-exports `Guard`, `Check`, `Verdict` and `ExternalInputs` from
`theustadlib.guard`. The same objects drive the wrapper, so its documented
behaviour ([wrapper guide](GENERIC.md)) is the API's too.
