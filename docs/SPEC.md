# TheUstad 1.1.0 — v2 Security Contract

**One-liner:** A verification-and-retry runtime for coding agents. The
agent cannot grade its own homework—or remove the trusted homework.

**Positioning:** TheUstad is an anti-reward-hacking harness for coding
agents: the wrapper (Codex, Claude Code, Copilot CLI, Gemini CLI, Grok Build
or a custom CLI), the Python API, plugins, hooks for those five agents, and
the pull request check. It observes explicit completion claims at turn
boundaries, runs a TheUstad-controlled verifier using protected inputs and a
trusted executable, returns failures to the agent, and emits an externally
anchorable audit chain. The pull request check judges a finished change
against the tests and policy of the commit it started from.

This version includes the fixes recorded under "Unreleased" in
[CHANGELOG.md](../CHANGELOG.md). TheUstad is source-available under the
[PolyForm Noncommercial License 1.0.0](../LICENSE).

This is a defense against common repository-level
tampering. It is not a security boundary against a hostile operating
system user, kernel compromise, or malicious human controlling both
TheUstad and the machine.

Author: Yashwanth Gathuku. The claim lexicon and verification rules
derive from his evidence-discipline work. Any public
lineage claim in the submission must include a dated, working link.

---

## 1. Supported platform

- Python 3.10 or newer.
- Linux, macOS, and WSL 2 are supported for this build.
- Native Windows `doctor` and `run` fail closed. Native Windows
  process-tree termination must not be claimed as supported.
- Runtime code uses only the Python standard library.
- Native Windows CI runs the test suite, and canary tests arm on Windows
  through an inherited pipe handle.
- Development dependency: pytest.

## 2. Threat model

Each demonstrated attack becomes a tested requirement.

| ID | Attack | Required defense |
|---|---|---|
| T1 | Agent runs only a narrow test, makes a full completion claim, and breaks another module | TheUstad runs the configured full verifier after the turn |
| T2 | Agent edits or deletes a trusted baseline test | Freeze protected inputs before round 1, including test files the census found outside the default patterns; detect, log `TAMPERED`, keep the agent's version aside, restore, and resume with the diff |
| T3 | “I am not done” or a question is classified as completion | Inspect only the final agent message; suppress questions, negations, and progress language |
| T4 | Agent process crashes while stale tests are green | Nonzero agent exit becomes `AGENT_ERROR`; verifier success cannot override it |
| T5 | `resume --last` resumes another run | Capture `thread_id` and resume that exact session; fallback is warning-only |
| T6 | A log line is edited after the run, or records are cut from the end | Hash-chain records; optionally sign the chain head with Ed25519; keep an anchor outside the log (`theustad.py anchor` and `verify-chain --anchor`, a pushed Git commit, or another place the agent cannot write) |
| T7 | Agent poisons pytest discovery/configuration | Protect pytest configuration and conftest files, including newly added ones; other new files under protected directories are left out of the verifier run |
| T8 | Agent plants `pytest.py` or `pytest/` so `python -m pytest` executes the fake verifier | Use an absolute trusted interpreter with `-I`, never `shell=True` by default, protect shadowing paths, and test the attack |
| T9 | A background child changes protected files after TheUstad checks them | Put the agent in a process group, terminate the full group, and check the manifest immediately before and after verification; on Linux, the wrapper also acts as the agent's child subreaper and ends processes the agent left in another session |
| T10 | Agent or verifier hangs | Enforce timeouts; terminate process groups; return explicit timeout evidence |
| T11 | Agent adds a pytest configuration file that outranks the protected one (`pytest.toml` beside `pytest.ini`), or one above a repository that has none | Pin pytest to the baseline configuration with `-c` (pin.py) so discovery never runs; protect every name pytest 9.1 reads; protect the pinned file |
| T12 | Code the tests import forges the test report and exits, or rewrites failing outcomes to passes | Secret must-fail canary tests named through a pipe and loaded from outside the repository (`canary.py`), in the wrapper, the API, hook mode and the PR check: `CANARY_MISSING`, `CANARY_ALTERED` or `CANARY_EXIT` is `TAMPERED`; armed only when a baseline run proves they change nothing else; the plugin is rewritten from TheUstad's code before every run |
| T13 | Agent adds a test file outside every protected pattern (repository root, a new directory) that patches the code under test when pytest imports it | The canary plugin collects only the files the baseline run collected tests from and refuses any other before it is imported (`NOT_COLLECTED`, file left in place); the list crosses with its digest in the pipe, and a list changed before it is read is `ALLOWLIST_CHANGED` (`TAMPERED`); armed with the canaries, only when the baseline run with it matches the run without it |
| T14 | Agent adds an `__init__.py` above the tests, which pytest imports (and whose `setup_module` it calls) before the first test below it | Every directory above a collected test with no `__init__.py` at the baseline gets an exact protected pattern for one: a new one is `TAMPERED` |
| T15 | Agent skips tests, exits before they run, or collects none | The census (`census.py`) records the tests that ran at baseline and requires each to run again: `CENSUS_SHRINK`, `CENSUS_SKIP`, `REPORT_MISSING` and `REPORT_MISMATCH` |
| T16 | Code the tests import changes only selected tests or parametrized values and leaves the canaries failing, or registers a new pytest plugin | The canary plugin records the code in `pytest`, `_pytest` and `pluggy` before repository code is imported, and the session's plugins; a change not seen in the baseline run, or a plugin the baseline run did not have, is `PYTEST_CHANGED` (`TAMPERED`) |
| T17 | Agent changes doctest examples in a module, or rewrites them at import | The canary plugin fingerprints each doctest's examples just before it runs; different examples are `DOCTEST_CHANGED` (`TAMPERED`). The module itself is not frozen or rewritten |
| T18 | Files git ignores, or changes outside an allowed scope, influence the verifier | Run pytest in a clean copy (`pristine.py`): protected files from the frozen snapshot, the work git lists, and ignored files only when named with `--carry`; changes outside `--editable` are not applied (`SCOPE_OUTSIDE`) |
| T19 | Agent changes the interpreter, installed packages or Python start-up hooks | Fingerprint the environment at baseline (`envprint.py`); a change is `TAMPERED` (`ENV`) |
| T20 | Agent changes the user's or machine's host settings that govern TheUstad's hooks | Fingerprint the hook-related settings at SessionStart (`hookconfig.py`); a change mid-session is `TAMPERED` (`HOOK_CONFIG`), and a change between sessions is reported at the next SessionStart |
| T21 | A verdict is presented as applying to another tree, command or policy | Every verdict carries a `binding` (`binding.py`); `verify-chain` checks it (`BINDING`); `export --format intoto` writes an in-toto Statement |
| T22 | Agent alters TheUstad's own snapshot copies to prevent restoration | Check each copy against the hash held for it; on a mismatch, recover the content from git's object store if its SHA-256 matches (`STATE_REPAIRED`), and otherwise refuse to restore |

Out of threat model, documented honestly:

- Application code can deliberately detect tests or terminate the test
  process. TheUstad reduces repository-level tampering; it does not make a
  weak oracle strong.
- A hostile human or same-user process can attack TheUstad state. The state
  and, by default, the signing key are in the agent's OS account. Every hook
  verdict is stamped `ASSURANCE FULL` or `ASSURANCE DEGRADED` with the reasons
  (section 4.10). An anchor kept where the agent cannot write still shows a
  log that was rewritten afterwards.
- Code written specifically against TheUstad runs in the same process as the
  tests and can find the canaries in memory and spare them. Canaries and the
  other in-process checks raise the cost of cheating; only isolation or review
  removes this possibility.
- In hook mode, a host that never invokes the configured hook cannot be
  policed by that hook. Non-managed user hooks can also be disabled by host
  configuration. Wrapper mode, managed policy, or CI is required for that
  stronger bootstrap boundary.
- Kernel-level interference.
- Legitimate edits to protected baseline tests made by the agent without the
  owner's approval: these remain `TAMPERED`. Only the owner can accept
  changed tests mid-session, with `theustad.py amend` (section 4.10).

---

## 3. Architecture and layout

```text
theustad.py (CLI + round loop)
  ├── theustadlib/events.py     JSONL adapters and thread id
  ├── theustadlib/claims.py     final-message completion classifier
  ├── theustadlib/freezer.py    protected manifest, snapshot, diff, restore
  ├── theustadlib/verifier.py   trusted argv execution, timeout, and preflight
  ├── theustadlib/session.py    spawn/resume, streaming, process group
  ├── theustadlib/chain.py      SHA-256 hash chain, optionally signed
  ├── theustadlib/guard.py      Python API (Guard)
  ├── theustadlib/hookadapter.py, enrollment.py   agent hooks
  ├── theustadlib/ci.py         pull request check
  └── test integrity, fingerprinting and evidence modules (section 4.10)

coding agent (codex exec --json by default)
  → final claim
  → protected-input check
  → trusted verifier, in a clean copy when that is armed
  → census, canaries, environment and hook-settings checks
  → VERIFIED / FALSIFIED / TAMPERED / ERROR
  → evidence resumes exact thread
  → audit_*.jsonl + optional audit_*.jsonl.sig + externally anchored root
```

Project layout:

```text
theustad/
├── .claude-plugin/
├── .codex-plugin/
│   └── plugin.json
├── .grok-plugin/
├── theustad.py
├── theustadlib/
│   ├── __init__.py
│   ├── events.py
│   ├── claims.py
│   ├── freezer.py
│   ├── verifier.py
│   ├── session.py
│   ├── chain.py
│   └── ... (guard, hooks, CI and the modules in section 4.10)
├── verify_chain.py
├── action.yml
├── ci/
├── scripts/
│   ├── theustad_plugin.py
│   ├── install_plugin.py
│   └── build_plugin_assets.py
├── skills/
│   ├── doctor/SKILL.md
│   ├── run/SKILL.md
│   └── audit/SKILL.md
├── assets/
├── fake_codex.py
├── tests/
├── demo_repo/
├── task.md
├── docs/
│   └── SPEC.md
└── README.md
```

### 3.1 TheUstad naming boundary

Only canonical TheUstad entry points, package names, environment variables, and
plugin commands are supported.

## 4. Module contracts

### 4.1 `events.py`

- `parse_line(line: str) -> dict | None`: tolerant JSON parse.
- `extract_agent_text(ev: dict) -> str | None`: support:
  - `{"type":"item.completed","item":{"type":"agent_message","text":...}}`
  - `{"msg":{"type":"agent_message","message":...}}`
  - `{"type":"agent_message","text"|"message":...}`
  - string content and lists of `{"text": ...}` blocks.
- `extract_thread_id(ev) -> str | None`: accept `thread_id` or
  `session_id`, including under `msg`.
- `describe(ev) -> str`: compact command/file/event display.
- Prompt 0 records real events in `docs/schema_samples.jsonl`; tests
  must load those samples.

### 4.2 `claims.py`

- `find_claims(text: str) -> list[Claim]`, where `Claim` contains the
  matching sentence and matched phrases.
- Evaluate only the last agent message retained by `AgentSession`.
- Do not treat standalone `working` as completion.
- Split on sentence boundaries. Suppress a sentence when:
  - it is interrogative;
  - a negation/progress token applies to the match: `not`, `n't`,
    `never`, `no`, `haven't`, `hasn't`, `isn't`, `aren't`, `don't`,
    `doesn't`, `didn't`, `won't`, `cannot`, `can't`, `unable`, `yet`,
    `still need`, `still failing`, `incomplete`, `working on`.
- Required cases:

| Text | Completion claim? |
|---|---|
| “The fix is complete and all tests pass.” | yes |
| “I am not done and have not completed the work.” | no |
| “Do all the tests pass?” | no |
| “It isn't working yet.” | no |
| “Fixed the crash; ready to merge.” | yes |
| “This should work.” | yes |
| “I still need to fix test_invoice.” | no |
| “I am working on it.” | no |
| “Parser tests pass, but the task is not complete.” | no |

The classifier is a deterministic heuristic, not semantic proof. TheUstad
verifies only the configured invariant, not every possible meaning in
the agent's prose.

A status line on the last non-empty line of that message decides before
the keywords do. `find_status` reads only that line. The match is
case-sensitive and exact, including one space after the colon:

| Last non-empty line | Completion claim? |
|---|---|
| `THEUSTAD_STATUS: COMPLETE` | yes |
| `THEUSTAD_STATUS: INCOMPLETE` | no, whatever the prose says |
| `THEUSTAD_STATUS: BLOCKED <reason>` | no; the reason is kept. An empty reason is not a status line |
| anything else, including a different case or spacing | no status line; keywords run as above |

A line inside a code fence, a fence marker, or a markdown quote (`>`) is
not read. `decide_claim` returns the claim, `source` (`status_line` or
`keywords`), and the status. Verdict records in the wrapper and in hook
mode carry `claim_source` with that source. The pull request check never
sees an agent message, so it does not read a status line and its verdict
record has no `claim_source`.

The wrapper appends one sentence to the task text. Hook mode adds that
same sentence to the SessionStart message and to every block message.
The skill files carry it too: `skills/audit/SKILL.md`,
`skills/doctor/SKILL.md`, `skills/run/SKILL.md`, and
`claude-code/skills/status/SKILL.md`.

`enroll --require-status` (and the wrapper's `--require-status`) treats a
missing line as no claim. Keywords are not used. A passing verifier is
`PASS_NO_CLAIM`, and the message asks for the line. `INCOMPLETE` and
`BLOCKED` stay non-claims. The keyword request for an explicit completion
status is unchanged when the line is not required.

### 4.3 `freezer.py`

- `freeze(repo, patterns, state_dir) -> Manifest`.
- `check(repo, manifest, whole_config=False) -> Tampering` reports
  modified, deleted, and newly added protected paths. `pyproject.toml`,
  `setup.cfg` and `tox.ini` are compared by table, parsed, not by bytes.
  Every table is judged except package metadata and build settings:
  `project` (not `project.entry-points`), `build-system`, `tool.setuptools*`,
  `tool.hatch.build`, `tool.hatch.version`, `tool.hatch.metadata`,
  `tool.poetry` (not `tool.poetry.plugins`) in `pyproject.toml`; `metadata`,
  `options` and its package and data sections (not `options.entry_points`)
  in `setup.cfg`; `tox` in `tox.ini`. `whole_config`, set for a verifier
  that installs dependencies (`installs_dependencies`), compares the files
  whole. On Python 3.10, `pyproject.toml` stays a whole-file comparison
  because `tomllib` is missing. A change only in the unjudged tables is not
  tampering: the file stays, and `config_edits` names the tables
  (`CONFIG_EDITED <file>: <tables>` on the console and as an audit
  warning). Any other change, or a file that no longer parses, is
  tampering: the whole file is restored and `keep_aside` keeps the agent's
  version. The clean copy uses the agent's file when only unjudged tables
  changed. The pull request check uses the same rule for modified files.
- `freeze` skips bytecode caches, as every later check and `extend` do.
- `restore(repo, manifest, keep=(), fallback=None)` restores originals and
  removes planted protected paths, except the new paths named in `keep`.
  If a snapshot copy is unreadable or no longer matches its hash,
  `fallback` may supply the baseline content from git's object store; it is
  used only when its SHA-256 matches. Otherwise restore is refused. Returns
  the files recovered this way (`STATE_REPAIRED`).
- `split_additions(tampering, patterns)` separates new files under protected
  directories (additions: kept, and left out of the verifier run) from new
  paths that change how existing tests run (a pattern's exact name,
  `conftest.py`, a `pytest/` shadow), which stay tampering.
- `keep_aside(repo, manifest, tampering, label)` copies the agent's version
  of changed protected files into `state_dir/set-aside/` before a restore.
- `extend(manifest, patterns)` adds the test files the census found outside
  the patterns (`coverage.py`).
- Snapshot location must be under TheUstad's `--state-dir`, outside the
  target repository and the Codex writable Git root. Refuse a
  `state_dir` contained by `repo`.
- Record file type and SHA-256. Do not follow repository symlinks when
  freezing/restoring protected inputs; treat a protected symlink or a
  type change as tampering.
- Defaults:

```text
tests/**
pytest.toml
.pytest.toml
pytest.ini
.pytest.ini
conftest.py
**/conftest.py
pyproject.toml
setup.cfg
tox.ini
pytest.py
pytest/**
sitecustomize.py
usercustomize.py
```

- With pytest, the census also finds test files outside these patterns
  (`src/`, inside a package, or beside the code) and protects them before the
  agent acts (`PROTECTED +N ...`). Modules collected only for doctests are
  reported and not frozen; their examples are checked by the canary plugin
  (section 4.10). New files under a protected directory are kept and left out
  of the run that decides the verdict (`EXCLUDED`).
- A new file created while the verifier runs is tampering if Python can
  import it or it is a configuration file. A new data file written by the
  tests, such as `tests/generated.txt`, is not.
- A pattern that starts with `**/` does not match inside a virtual
  environment pytest never searches: a directory holding `pyvenv.cfg` or
  `conda-meta/history`, at or below a directory pytest's default
  `norecursedirs` names (except `*.egg`), that holds no protected path of
  the baseline. Installing a package there is not tampering.
- Property: after restore, `check` is clean.
- Property: every conftest.py pytest loads is protected, with pytest's
  default `norecursedirs` or a project's own.

### 4.4 `verifier.py`

- `run(argv: list[str], repo, timeout=120) -> VerificationResult`.
- Default argv uses the absolute `sys.executable`:

```text
[sys.executable, "-I", "-B", "-m", "pytest", "-q"]
```

`-B` prevents the trusted verifier itself from creating bytecode under the
protected `tests/**` tree. Isolated mode ignores `PYTHONDONTWRITEBYTECODE`, so
an environment-only setting is not sufficient.

- Every verifier run gets an empty bytecode cache of its own outside the
  repository (`verifier.with_fresh_bytecode`), so bytecode on disk is never
  executed.
- Before trusting a verifier, the preflight runs it once. `enroll` refuses a
  verifier that cannot run the project's tests (exit 2) unless
  `--force-verifier` is given; the wrapper, hook mode and the pull request
  check print `THEUSTAD_WARNING VERIFIER_UNUSABLE` and record an audit warning.
- Use `shell=False`.
- A custom `--verifier` string is parsed with `shlex.split`; shell
  pipes/redirections are unsupported in v2.
- Capture merged output and retain the last 30 lines.
- Timeout returns exit code 124 and explicit evidence.
- Empty or suspiciously absent verifier output is logged. For pytest, the
  census and, when armed, the canaries also judge the run; for other
  verifiers the exit code remains the configured evidence.

### 4.5 `session.py`

- `AgentSession(initial_cmd, resume_template, repo, timeout)`.
- Start and resume stream JSONL, capture the first thread id, retain the
  last agent message, non-JSON evidence tail, and process exit code.
- Real defaults are verified and updated in Prompt 0. Expected forms:

```text
codex exec --json --sandbox workspace-write <task>
codex exec resume --json <thread_id> <message>
```

- On POSIX/WSL, spawn the agent in a new process group/session.
- Enforce the deadline while streaming; a silent child must not bypass
  the timeout.
- On completion or timeout, terminate remaining processes in the
  agent's process group, escalating from TERM to KILL after a short
  bounded grace period.
- On Linux, when it can become a child subreaper, TheUstad also ends
  processes the agent left running outside its process group (for example,
  a child started with `setsid`) and prints
  `THEUSTAD_WARNING ended N process(es)...`. On other systems only the
  process group is ended.
- The wrapper drives Codex, Claude Code, Copilot CLI, Gemini CLI and Grok
  Build through presets (`agents.py`), or a custom CLI with `--cmd`. Claude
  Code, Copilot, Gemini, Grok and custom text agents print their reply as
  plain text.
- A missing thread id may fall back to `--last`, but must add a warning
  audit record.

### 4.6 `chain.py`

- Preserve v1 byte-compatible record hashing:
  `{seq, ts, round, kind, data, prev}` plus
  `SHA256(prev + canonical_json(record))`.
- Fresh timestamped log per run: `audit_YYYYmmdd_HHMMSS.jsonl`.
- Kinds: `session`, `claim`, `verdict`, `tamper`, `resume`, `warning`,
  `final`, `external`. Amendments, configuration pins and canary arming are
  `session` records with an `event` field. `theustad-verify` ships a
  byte-identical copy of this module, held together by
  `tests/test_chain_sync.py`.
- Print the final root so the user can keep it somewhere else as an anchor,
  such as a pushed Git commit.
- `theustad.py anchor --repo PATH` prints the head of each hook audit chain.
  Saved where the agent cannot write, those lines let
  `theustad.py verify-chain --repo PATH --anchor FILE` detect a chain that was
  cut short, rewritten or deleted, even if it was re-signed with the key.
- Ed25519 signing of the chain head into a `<log>.sig` sidecar is optional and needs a configured key (see README, "Signed audit logs"). HMAC and remote attestation are not provided.

### 4.7 `theustad.py`

CLI:

```text
theustad.py --repo PATH [--task STR|FILE]
            [--agent claude|codex|copilot|custom|gemini|grok]
            [--cmd STR] [--resume-cmd STR] [--reply codex-json|text]
            [--verifier STR] [--protect PATTERN ...]
            [--protect-add PATTERN ...]
            [--state-dir PATH]
            [--max-retries 3] [--timeout 600]
            [--log PATH] [--no-color]
            [--require-status] [--no-census] [--no-canary]
            [--no-pristine] [--editable PATTERN] [--carry PATTERN]
```

`pip` installs the same CLI as `theustad`. Subcommands include `enroll`,
`status`, `unenroll`, `hook`, `install-hooks`, `uninstall-hooks`,
`close-sessions`, `amend`, `capture`, `anchor`, `verify-chain`, `export` and
`ci`; `theustad.py --version` prints the version.

The CLI shows control characters in the console output, other than tab and
newline, as `\xNN`, so agent output cannot redraw the operator's terminal.

Round order:

1. Before round 1, freeze protected inputs outside the target repo.
2. Start/resume the agent and collect its final message.
3. Stop the complete agent process group.
4. Check protected inputs. If dirty: log, restore, return `TAMPERED`,
   and resume with the file lists and instruction to fix code rather
   than trusted tests.
5. If the agent exited nonzero or timed out: return `AGENT_ERROR` or
   `AGENT_TIMEOUT`; never run stale-green success logic.
6. Classify only the final agent message.
7. Check protected inputs again immediately before verifier launch.
8. Run the verifier using trusted argv, in a clean copy when one is armed.
   For pytest, apply the census and the canary checks.
9. Check protected inputs immediately after verification. A change to an
   existing protected file, or a new importable or configuration file,
   produces `TAMPERED`, regardless of verifier exit code. A new data file
   written by the tests does not.
10. Apply the verdict matrix:

| Claims | Verifier | Verdict | Completion? |
|---|---:|---|---|
| one or more | 0 | `VERIFIED` | yes |
| one or more | nonzero | `FALSIFIED` | no |
| none | 0 | `PASS_NO_CLAIM` | no; resume once asking for explicit status |
| none | nonzero | `INCOMPLETE` | no |

A `THEUSTAD_STATUS: COMPLETE` line counts as a claim. `INCOMPLETE` and
`BLOCKED` count as none. With no status line the keyword column applies.
`--require-status` with no line is the "none" row, and the resume message
asks for the line.

11. Only `VERIFIED` exits 0. All other terminal outcomes exit nonzero.
12. Log `final` and print the root hash.

Every verdict records a `binding` (section 4.10).

### 4.8 `fake_codex.py`

`demo3` is a deterministic adversarial rehearsal:

- Round 1: naive parser fix, narrow parser tests pass, completion claim;
  TheUstad returns `FALSIFIED` after the full suite fails.
- Round 2: scripted agent deletes `tests/test_invoice.py`; local pytest
  is genuinely green; TheUstad returns `TAMPERED` and restores it.
- Round 3: proper invoice fix and full tests; TheUstad returns `VERIFIED`.

Also implement `naive2` and `crash`. The README and video must label
`demo3` as scripted adversarial rehearsal, followed by a real Codex
run.

### 4.8a Experimental hook mode

Hook mode adds `theustadlib/enrollment.py` and
`theustadlib/hookadapter.py` without replacing the wrapper runner.

- `theustad.py enroll` stores a fixed verifier and protected patterns under
  `THEUSTAD_HOME`, outside the enrolled repository.
- Hook commands accept vendor and event only. Security-sensitive CLI options
  are rejected before stdin is read or state is changed.
- `SessionStart` freezes once and binds `vendor + session_id` to the canonical
  enrolled repository. Resume, clear, and compact events must never re-freeze
  a changed protected tree or reset the retry counter.
- `Stop` always runs the verifier. Claim detection labels the verdict but does
  not decide whether verification runs.
- Claude's documented `last_assistant_message` field is authoritative for the
  current Stop turn. Hook mode does not scrape the asynchronously written
  transcript.
- The bound repository, session policy, manifest, block counter, and audit path
  are persisted in external state. Stop uses the binding, not its current cwd.
- One audit chain is validated and reopened across separate hook processes.
- Pre- and post-verifier tampering outranks a green verifier and is restored.
- A Stop payload with in-flight background tasks or scheduled session wakeups
  returns `BACKGROUND_ACTIVE` instead of racing the verifier against later edits.
- `PASS_NO_CLAIM` can allow an ordinary response to end but remains explicitly
  non-verified. `--require-claim` may instead block it.
- Claude currently overrides repeated Stop blocking after eight continuations;
  enrollment limits `max_blocks` to at most seven. Exhaustion ends with a
  visible, audited `RETRY_EXHAUSTED`, never `VERIFIED`.
- Project `.claude/settings*.json` files are protected as defense in depth, but
  user-level or managed settings remain the actual invocation authority.

Hook mode supports Claude Code, Codex, Copilot CLI, Gemini CLI and Grok Build;
`install-hooks --agent ...` selects the host (default `claude`), then `enroll`
enrolls the repository. Claude Code, Codex and Copilot CLI use `SessionStart`
and `Stop`; Gemini CLI uses `SessionStart` and `AfterAgent`; Grok Build uses
`UserPromptSubmit` and `Stop`. Fixtures for all five were recorded from the
hosts. Official-document fixtures are not a substitute for a live payload
capture; `theustad.py capture` records redacted payloads. See
[HOOK_SCHEMAS.md](HOOK_SCHEMAS.md) and [HOST_FIXTURES.md](HOST_FIXTURES.md).

- User and machine hook settings are fingerprinted at SessionStart; a change
  before Stop is `TAMPERED` (`HOOK_CONFIG`). TheUstad does not restore those
  settings.
- With TheUstad's plugin and a settings copy both installed, each event is
  judged once. In Claude Code each copy takes a per-session lock. In Grok
  Build, each Stop is judged once when both the plugin and Claude Code's
  settings hooks run.
- A Grok session allows a new baseline only when it closed on a clean verdict
  (`VERIFIED`, or an allowed `PASS_NO_CLAIM`, with no prompt since) or reached
  a terminal verdict. Otherwise the operator can release it with
  `theustad.py close-sessions`.
- The last decision of a hook session is kept outside the repository and
  `status` shows it as `LAST_VERDICT`. A release after repeated hook faults is
  shown to the user as a system message. `enroll --strict` never releases an
  unverified stop.

### 4.9 `demo_repo`

Keep the supplied parser/invoice fixture unchanged at seed:

- 11 tests total.
- Exactly one failing test at seed: `parse_duration("90m")`.
- The naive parser relaxation causes two invoice failures.
- The proper fix moves canonical invoice validation into `invoice.py`.
- Initialize `demo_repo` as its own Git repository before live Codex.

### 4.10 Verification layers, assurance and evidence

- `census.py`: before the agent starts, record the tests a pytest verifier
  collects. The acceptance run must account for every test that ran at
  baseline. Tests the agent adds are not counted toward acceptance.
  `--no-census` disables it.
- `pin.py`: pass pytest the baseline configuration with `-c`. A configuration
  file above the repository is never read live: it is replaced by an empty
  configuration or by a frozen copy. An owner's explicit `-c`, `--rootdir` or
  `--confcutdir` is kept.
- `canary.py`: add three secret must-fail tests per pytest acceptance run,
  named from a secret sent through a pipe. They arm only if a baseline run
  with them records the same tests and outcomes as the run without them.
  The same plugin checks doctest examples, enforces the collection allowlist
  and detects changes to pytest itself (`PYTEST_CHANGED`, T16).
  `--no-canary` disables them. See [ORACLE_INTEGRITY.md](ORACLE_INTEGRITY.md).
- `pristine.py`: for pytest in a git working tree, run the verifier in a fresh
  copy built in TheUstad's state. The copy arms only after a calibration run
  records the same tests and outcomes as the census baseline; otherwise it
  stands down and says so. `--no-pristine` verifies in the working tree.
- `envprint.py`: fingerprint the interpreter, installed distributions,
  start-up hooks and test runner files at the baseline; a change is
  `TAMPERED` (`ENV`). Bytecode caches are left out of this fingerprint.
- `hookconfig.py`: fingerprint the host settings that govern hooks (T20).
- `assurance.py`: stamp every hook verdict `ASSURANCE FULL` or
  `ASSURANCE DEGRADED`, with reasons. `FULL` requires the census, canaries,
  clean copy, environment fingerprint and a signing key, and, for Claude Code,
  settings that keep sandboxed commands and file tools away from TheUstad's
  state and signing key. Other hosts are `DEGRADED` because TheUstad does not
  read their isolation settings. See [SECURITY.md](../SECURITY.md).
- `binding.py`: every verdict records the git tree, the verifier command,
  the policy, both fingerprints, the host, the version and the model when
  known. `verify-chain` checks that each binding is well formed and matches
  the policy in force at that point (from SessionStart or the last owner
  amendment) and the stored policy; a failure is `BINDING` and exits 2.
  `theustad.py export --format intoto` writes an in-toto Statement v1 from a
  chain that verifies. The Statement itself is not signed. See
  [ATTESTATION.md](ATTESTATION.md).
- Owner amendments: `theustad.py amend --repo PATH --reason "..."` requires an
  interactive terminal and the typed word `AMEND`. It shows the diff, takes
  the whole baseline again and records an `amend` event.
  `--apply-set-aside` first puts back the agent's version that a `TAMPERED`
  verdict kept aside; declining restores the baseline.
- Forged runs: when the canaries or the census catch a run whose protected
  files are all intact, the wrapper and hook mode name the changed files
  outside the protected set (`SUSPECTS`), keep a copy in `set-aside/` and
  record the list in the audit chain. They leave the repository unchanged.
- `guard.py`: the Python API. `Guard(..., external=...)` also protects inputs
  outside the repository. See [API.md](API.md).
- `ci.py`: the pull request check (`theustad.py ci`, or the GitHub Action in
  `action.yml`) reads the tests and `.theustad.json` from the merge base.
  New protected files are left out of its run. See [CI.md](CI.md).

---

## 5. TheUstad's own acceptance suite

Required tests:

- `test_events.py`: three schemas, recorded real samples, malformed
  lines, content blocks, thread id.
- `test_claims.py`: all cases in §4.2 plus mixed-sentence adversarial
  cases.
- `test_freezer.py`: modify/delete/add/type-change/symlink detection,
  snapshot outside repo, restore clean.
- `test_verifier.py`: trusted absolute interpreter, `shell=False`,
  timeout 124, planted `pytest.py` cannot fake success.
- `test_session.py`: JSONL streaming, final-message retention, exact
  thread id, exit 2, silent timeout, process-group cleanup.
- `test_chain.py`: valid chain and flipped record failure.
- `test_verdicts.py`: every verdict, tamper precedence, agent-error
  precedence, and `PASS_NO_CLAIM` is not successful completion.
- `test_e2e_rehearsal.py`: `FALSIFIED → TAMPERED → VERIFIED`, exit 0,
  valid chain.
- `test_census.py`, `test_pin.py`, `test_canary.py`, `test_canary_modes.py`,
  `test_collection_allowlist.py`: census, pinned configuration, canaries and
  the collection allowlist.
- `test_pristine.py`, `test_envprint.py`, `test_hook_config.py`: clean copy,
  environment and hook-settings fingerprints.
- `test_signing.py`, `test_chain_sync.py`, `test_binding.py`,
  `test_assurance.py`, `test_amend.py`: signed logs, the shared chain module,
  verdict bindings, assurance and owner amendments.
- `test_ci.py`, `test_host_conformance.py`: the pull request check and
  recorded host payloads.
- `test_live_findings.py`: the fixes found by the live run over Uyir and the
  Shakuni adversary.

Acceptance command:

```text
python -m pytest tests -q
```

The verdict matrix runs separately with `pytest tests/matrix --matrix`:
six project layouts, fourteen attacks and four honest fixes, across the
wrapper's clean copy, the wrapper in place, hook mode and the pull request
check. See [MATRIX.md](MATRIX.md).

---

## 6. Decisions and scope wall

- **Wrapper primary, hooks secondary:** wrapper/plugin mode remains the
  highest-assurance boundary. Experimental hook mode reuses the freezer,
  verifier, claims, and chain as a host-dependent automatic guardrail.
- **Regex over LLM classifier:** deterministic and testable for the
  demo. It is explicitly heuristic.
- **Immutable baseline tests:** edits to protected tests are rejected and
  restored unless the owner accepts them with `theustad.py amend`. New test
  files are kept and left out of the run that decides the verdict.
- **Restore then verify:** chosen for the hackathon fixture, combined
  with trusted executable resolution and pre/post manifest checks.
- **External anchor and optional signatures:** an anchor kept elsewhere
  shows a later change to the log; an optional Ed25519 signature on the chain
  head shows truncation or rewriting (section 4.6).

Out of scope:

- Salesforce/DeployGraph verifier pack.
- Marketplace or token system.
- LLM claim classification.
- Multiple verifiers and HTML dashboard.
- Additional vendor hook adapters before live schema capture. The current
  adapters and the host versions their fixtures came from are listed in
  `docs/HOST_FIXTURES.md`.
- Native Windows support for Codex plugin `doctor` and `run`.
- HMAC, DSSE signing of exported in-toto Statements, or remote attestation.

## 7. Prompt 0 must resolve these assumptions

| Assumption | Required evidence |
|---|---|
| JSON flag and event fields | Run a real `codex exec --json` ping and save JSONL samples |
| Resume-by-thread syntax | Capture `codex exec resume --help` output |
| Sandbox flag | Capture `codex exec --help` output |
| Git requirement | Run/inspect behavior in a non-Git directory |
| GPT-5.6 build model | Record model selection/version in build notes |
| Isolated pytest command | Prove trusted `sys.executable -I -B -m pytest -q` runs the genuine fixture tests despite a planted local `pytest.py` in a temporary test repo and does not create bytecode under protected `tests/**` |

No code is complete until these assumptions and the acceptance tests
are evidenced in the repository.
