# Getting started with TheUstad

A coding agent says "done". TheUstad checks whether that is true, against
tests the agent could not change. It freezes your tests and test
configuration before the agent starts, puts back anything protected the agent
edits or deletes, runs your test command, and only says `VERIFIED` when the
agent claims to be finished **and** the untouched tests pass. Every step goes
into a SHA-256 audit chain.

This guide takes you from nothing to a working setup, step by step. To
see it work first, [See it work](EXAMPLES.md) runs one trial project through
Claude Code, Codex, Grok Build and Antigravity.

1. [Install TheUstad](#1-install-theustad) (once per machine)
2. [Choose how to use it](#2-choose-how-to-use-it)
3. [Pull request check](#3-pull-request-check) (GitHub Action)
4. [Hooks inside your agent](#4-hooks-inside-your-agent) (Claude Code, Codex, Copilot, Gemini, Grok)
5. [Plugins](#5-plugins) (Claude Code, Codex, Grok Build)
6. [Wrapper: TheUstad runs your agent](#6-wrapper-theustad-runs-your-agent) (any agent CLI)
7. [Python API: your program runs your agent](#7-python-api-your-program-runs-your-agent)
8. [Using TheUstad in your other projects](#8-using-theustad-in-your-other-projects)
9. [Try it end to end](#9-try-it-end-to-end)
10. [Troubleshooting](#10-troubleshooting)
11. [Uninstall](#11-uninstall)

## What you need

- Linux, macOS, or Windows through WSL 2. The pull request check runs on any
  GitHub runner.
- Python 3.10 or newer, and Git.
- A project whose tests run with one command, for example
  `python -m pytest -q`, `npm test` or `go test ./...`.
- For hooks, the wrapper or a plugin: the agent CLI itself, installed and
  signed in.

## 1. Install TheUstad

Install it **outside** the projects it will check. An agent can edit
anything inside the repository it works in, including a copy of TheUstad
there; `status` reports hooks that run such a copy as `unsafe`, and the
Claude Code plugin will not rely on them.

### Option A: pip (recommended)

```bash
python3 -m venv ~/.local/share/theustad/venv
~/.local/share/theustad/venv/bin/pip install "git+https://github.com/YashwanthGathuku/theustad.git@master"
mkdir -p ~/.local/bin && ln -sf ~/.local/share/theustad/venv/bin/theustad ~/.local/bin/theustad
theustad --version
```

`~/.local/bin` must be on your `PATH`. This installs from the repository's
`master` branch; TheUstad is not yet published on PyPI, and there is no
`v1.1.0` tag. To install a fixed version instead, pin a commit:
`"git+https://github.com/YashwanthGathuku/theustad.git@<commit-sha>"`.
TheUstad itself needs nothing beyond the Python standard library.

TheUstad is free for noncommercial use under the PolyForm Noncommercial
License 1.0.0; commercial use needs a license from the author (see the
README's License section).

### Option B: a clone

```bash
git clone https://github.com/YashwanthGathuku/theustad.git ~/theustad
python3 ~/theustad/theustad.py --help
```

Wherever this guide says `theustad`, a clone user types
`python3 ~/theustad/theustad.py`. Keep the clone where it is: installed hooks
point at its absolute path.

### Check it

```bash
theustad --help        # the wrapper's options
theustad ci --help     # the pull request check
```

## 2. Choose how to use it

| Way | TheUstad checks the agent... | Works with | Strength |
|---|---|---|---|
| [Pull request check](#3-pull-request-check) | when its change reaches a pull request | any agent, or a person | Strongest for teams: the change cannot edit its own judge |
| [Hooks](#4-hooks-inside-your-agent) | every time the agent tries to stop | Claude Code, Codex CLI, Copilot CLI, Gemini CLI, Grok Build | Automatic while you work |
| [Plugins](#5-plugins) | like hooks (Claude Code, Grok Build), or as a protected child task (Codex) | Claude Code, Codex, Grok Build | Nothing to wire by hand |
| [Wrapper](#6-wrapper-theustad-runs-your-agent) | after each run of the agent, which TheUstad starts and resumes | Claude Code, Codex, Copilot, Gemini, Grok, or any CLI | Strongest single-run boundary: TheUstad owns the agent process |
| [Python API](#7-python-api-your-program-runs-your-agent) | whenever your code calls `check()` | any agent your program drives | For orchestrators and custom tools |

They combine. A common setup: **hooks** on each developer's machine, so the
agent is sent back while it works, and the **pull request check** in CI, so
nothing merges without passing the tests it started from.

Every way needs two decisions about each project:

- **The verifier**: the command that decides whether the work is done. Use the
  project's own environment, for example
  `/path/to/project/.venv/bin/python -m pytest -q`. The default is pytest
  under the Python that runs TheUstad, which usually cannot import your
  project.
- **The protected inputs**: what the agent may not change. The default covers
  Python tests and their configuration: `tests/**`, `conftest.py`,
  `**/conftest.py`, `pytest.ini`, `pyproject.toml`, `setup.cfg`, `tox.ini`,
  `pytest.py`, `pytest/**`, `sitecustomize.py`, `usercustomize.py`. Add yours
  with `--protect-add`, or replace the list with `--protect`. With pytest,
  TheUstad also protects every test file the verifier collects, wherever it
  lives (`src/pkg/tests/`, a `test_*.py` beside the code), and says so:
  `PROTECTED +N ...`.

## 3. Pull request check

TheUstad runs in GitHub Actions on every pull request. It reads the tests and
its policy from the commit the pull request started from, so a pull request
that weakens a test is `TAMPERED`, not green.

**Step 1.** Add `.github/workflows/theustad.yml` to the project:

```yaml
name: TheUstad
on:
  pull_request:

permissions:
  contents: read

jobs:
  theustad:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0          # the merge base must be in the clone
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: python -m pip install pytest -r requirements.txt   # your install step
      - uses: YashwanthGathuku/theustad@<full-commit-sha>
        with:
          python: python
```

Replace `<full-commit-sha>` with a commit of this repository, so a pull
request cannot change the checker either. Replace the install step with
yours.

**Step 2 (optional).** Commit a policy, `.theustad.json`, to your default
branch:

```json
{
  "verifier": "python -m pytest -q",
  "protect_add": ["fixtures/**"],
  "census": true,
  "timeout": 900
}
```

**Step 3.** Make the job a **required status check** (Settings → Branches or
Rules → require status checks → `theustad`). Without that, a pull request
that deletes the workflow step simply skips the check.

**Step 4.** Put `.github/` and `.theustad.json` under `CODEOWNERS` with
required code-owner review.

**Step 5.** Open a pull request. The job ends with `VERIFIED`, `FALSIFIED` or
`TAMPERED` and a summary of why.

To run the same check locally before pushing:

```bash
theustad ci --base origin/main
```

Details, every input, and what the check cannot see: [CI guide](CI.md).

## 4. Hooks inside your agent

Hooks run inside the agent. When the agent starts, TheUstad freezes the
protected files; when it tries to stop, TheUstad checks them, runs the
verifier, and sends the agent back with the evidence if the work is not done.
Hooks act only in repositories you **enroll**.

**Step 1. Install the hooks once** for each agent you use:

| Agent | Command | One extra step |
|---|---|---|
| Claude Code | `theustad install-hooks` | In Claude Code, run `/hooks` and check both are listed |
| Codex CLI | `theustad install-hooks --agent codex` | Start `codex`, run `/hooks`, and **trust** both TheUstad hooks; untrusted hooks never run |
| Copilot CLI | `theustad install-hooks --agent copilot` | None |
| Gemini CLI | `theustad install-hooks --agent gemini` | Trust the project folder when Gemini asks; it runs no hooks in an untrusted folder |
| Grok Build | `theustad install-hooks --agent grok` | None |

`install-hooks` keeps everything else in the agent's settings, writes a
backup first, and replaces any older TheUstad entry. Add `--dry-run` to see
the result without writing it.

**Step 2. Enroll each project**, from your own terminal, not through the
agent:

```bash
theustad enroll --repo /path/to/project \
  --verifier "/path/to/project/.venv/bin/python -m pytest -q" --calibrate
```

`--calibrate` runs the verifier three times and refuses a deadline it cannot
meet. For a project whose tests are not Python, name its test command and
protect its tests, for example
`--verifier "npm test" --protect "test/**" "package.json" "jest.config.js" --no-census`.
The policy is stored under `~/.theustad`, outside the project.

**Step 3. Check the setup:**

```bash
theustad status --repo /path/to/project
```

You want `ENROLLED` and, for each agent you use, `..._HOOKS installed`. Any
other state says what to fix; see [Troubleshooting](#10-troubleshooting).

**Step 4. Start a new agent session in the project** and work as usual. When
the agent stops:

| Agent's last message | Tests | Result |
|---|---|---|
| Claims it is done | pass, all still run | Stop allowed: `VERIFIED` |
| Claims it is done | fail | Stop blocked; the agent gets the failing output |
| Anything | a protected file was changed | Stop blocked; the file is restored and the agent's version kept: `TAMPERED` |
| Anything | a new test file was added | Judged by the tests the session started with; the new file stays and is named |
| No claim | pass | Allowed: `PASS_NO_CLAIM`, which is not `VERIFIED` |
| Blocked too often | | `RETRY_EXHAUSTED`, never reported as `VERIFIED` |

**Step 5. Check the audit chain** whenever you want proof of what happened:

```bash
theustad verify-chain --repo /path/to/project
```

Agent-specific notes: [Claude Code](CLAUDE_CODE.md), [Codex CLI](CODEX.md),
[Copilot CLI](COPILOT.md), [Gemini CLI](GEMINI.md), [Grok Build](GROK.md).

## 5. Plugins

### Claude Code plugin

The plugin gives Claude Code the same two hooks without editing your
settings, plus a read-only `/theustad:status` skill.

**Step 1.** Install it:

```bash
claude plugin marketplace add YashwanthGathuku/theustad
claude plugin install theustad@theustad
```

Inside Claude Code the same steps are `/plugin marketplace add
YashwanthGathuku/theustad` and `/plugin install theustad@theustad`.

To install from a branch or a release tag instead of the default branch, add
it to the source: `YashwanthGathuku/theustad@<branch-or-tag>`. Claude Code
cannot pin a commit id; a tag keeps you on one reviewed version.

**Step 2.** Enroll each project as in [section 4, step 2](#4-hooks-inside-your-agent),
with an installed `theustad` or with the plugin's own copy, whose path
`/theustad:status` prints.

**Step 3.** Start a new Claude Code session in the project and run
`/theustad:status`. From your terminal, `theustad status --repo ...` shows
`CLAUDE_PLUGIN installed`.

The plugin's hooks run the first `python3` on your `PATH` that lies outside
the project, so Python 3.10+ must be installed outside it. If you also
installed settings hooks with `install-hooks`, the plugin stands down and the
settings hooks do the work, so a session is never checked twice.

### Codex plugin

The Codex plugin runs a task as a separate child Codex session that TheUstad
controls, then reports its verdict.

**Step 1.** Install it from GitHub:

```bash
codex plugin marketplace add YashwanthGathuku/theustad
codex plugin add theustad@theustad
```

To install a particular version, add `--ref <branch, tag or commit>` to the
first command.

**Step 2.** Give it a Python with pytest, outside any project, and check that
Codex is logged in:

```bash
python3 -m venv "$HOME/.local/share/theustad/plugin-venv"
"$HOME/.local/share/theustad/plugin-venv/bin/python" -m pip install --upgrade pip pytest
codex login status
```

**Step 3.** Restart Codex, then in a new task:

```text
$theustad:doctor Check this Git repository with the Python at ~/.local/share/theustad/plugin-venv/bin/python.
$theustad:run Implement the task in /absolute/path/to/task.md and report CHILD_THREAD, FINAL, AUDIT_LOG, and AUDIT_ROOT exactly.
$theustad:audit Verify the exact absolute AUDIT_LOG path emitted by the completed run.
```

`$theustad:doctor` must end with `THEUSTAD_DOCTOR_OK`. To install from a
clone instead, or on WSL 2, see the [plugin guide](PLUGIN_GUIDE.md).

### Grok Build plugin

The plugin gives Grok Build TheUstad's Grok hooks without editing your
settings:

```bash
grok plugin install YashwanthGathuku/theustad --trust
grok inspect      # Hooks: inline  plugin: theustad
```

`--trust` lets Grok run the plugin's hooks; without it Grok installs nothing.
Then enroll each project as in [section 4, step 2](#4-hooks-inside-your-agent),
and `theustad status` shows `GROK_PLUGIN installed`. Its hooks run the first
`python3` on your `PATH` outside the project, as the Claude Code plugin's
do. If you also installed `theustad install-hooks --agent grok`, the plugin
stands down for those. Details: [Grok Build](GROK.md).

## 6. Wrapper: TheUstad runs your agent

The wrapper starts the agent itself on a task, judges the result, and
resumes the same agent session with the evidence until the work is
`VERIFIED` or the retries run out. TheUstad owns the agent process, so no
hook can be switched off or skipped.

**Step 1.** Write the task in a file, or pass it as text.

**Step 2.** Run the wrapper with your agent:

```bash
theustad --repo /path/to/project --agent claude \
  --task task.md \
  --verifier "/path/to/project/.venv/bin/python -m pytest -q"
```

`--agent` is one of:

| `--agent` | Runs | Reads the reply from |
|---|---|---|
| `codex` (default) | `codex exec --json --sandbox workspace-write` | Codex's JSON events |
| `claude` | `claude -p --session-id ... --permission-mode acceptEdits` | stdout |
| `copilot` | `copilot -p ... --allow-all-tools -s --session-id ...` | stdout |
| `gemini` | `gemini -p ... --approval-mode auto_edit --session-id ...` | stdout |
| `grok` | `grok -p ... --always-approve --session-id ...` | stdout |
| `custom` | your own `--cmd` | stdout |

**Step 3.** Read the result. The last lines are, for example:

```text
ROUND 1 TAMPERED
ROUND 2 VERIFIED
FINAL VERIFIED
AUDIT_LOG /tmp/theustad-state-.../logs/audit_....jsonl
AUDIT_ROOT 3f2a...
```

Exit code `0` means `VERIFIED`; anything else means it is not.

**Any other agent CLI** (aider, opencode, an in-house tool, a script) runs
with `--agent custom`. `{task}` is replaced by the task, and the agent's
stdout is its reply. For example, with aider's flags (check your own CLI's
`--help` for its):

```bash
theustad --repo . --task task.md --agent custom \
  --cmd "aider --yes-always --message {task}"
```

Without `--resume-cmd`, the agent is started again on the task together with
what TheUstad found. If your CLI can continue a session, say how: `{session}`
is an id TheUstad chooses for the run, and `{message}` is what TheUstad
found:

```bash
theustad --repo . --task task.md --agent custom \
  --cmd "my-agent --session {session} --prompt {task}" \
  --resume-cmd "my-agent --session {session} --prompt {message}"
```

Every preset, the permissions each one grants, and how to change them:
[wrapper guide](GENERIC.md).

## 7. Python API: your program runs your agent

When your own code drives the agent, a `Guard` does the checking:

```bash
# into your program's own environment:
pip install "git+https://github.com/YashwanthGathuku/theustad.git"
```

```python
from theustad import Guard

with Guard("/path/to/project", verifier="python -m pytest -q") as guard:
    reply = run_my_agent("Fix the failing parser test.")   # your code
    result = guard.check(reply)
    while not result.verified and result.feedback and len(guard.checks) < 4:
        reply = run_my_agent(result.feedback)
        result = guard.check(reply)

print(result.verdict.value)   # VERIFIED, FALSIFIED, TAMPERED, ...
print(guard.root)             # SHA-256 head of the audit chain
```

Creating the `Guard` freezes the protected files and records the tests,
**before** the agent runs. Call `check()` each time the agent stops. Full
reference: [API guide](API.md).

## 8. Using TheUstad in your other projects

For each project:

1. **Pick the verifier.** The exact command your CI runs for tests, from the
   project's own environment.
2. **Pick what to protect.** The tests and everything that configures them.
   Defaults cover Python projects. For others, protect the test folders and
   the test runner's configuration, and pass `--no-census` (the test census
   reads pytest only):

   | Project | Verifier | Protect |
   |---|---|---|
   | Python | `.venv/bin/python -m pytest -q` | defaults |
   | JavaScript (Jest) | `npx jest --ci` | `tests/**` `__tests__/**` `src/*.test.*` `src/*.spec.*` `jest.config.*` `package.json` |
   | Go | `go test ./...` | `*_test.go` `go.mod` |
   | Rust | `cargo test` | `tests/**` `Cargo.toml` |

   A pattern's `*` also matches `/`, so `*_test.go` covers every directory,
   and `src/*.test.*` every test file under `src/`.

   - **Python:** keep the virtual environment in `.venv/` or `venv/`. pytest
     loads no conftest.py from it, so the defaults leave it out, and a
     package the agent installs or upgrades there is not tampering. Under
     another name, such as `env/`, the conftest.py files packages ship are
     protected, and installing a package that ships one counts as tampering.
   - **JavaScript:** protect test files beside the code by the folder they
     live in (`src/`, `lib/`, ...), never as a bare `*.test.*`. That would
     also match the test files inside `node_modules`, and a package the agent
     installs would count as tampering.
   - **Rust:** keep the acceptance tests in `tests/`. TheUstad protects whole
     files, and a `#[cfg(test)]` module in `src/` shares its file with the
     code the agent has to change.

3. **Enroll it** for hooks (`theustad enroll --repo ...`), **and/or** add the
   [pull request check](#3-pull-request-check) workflow, with the same
   verifier and patterns in `.theustad.json`.
4. **Check it**: `theustad status --repo /path/to/project`.

One installation of TheUstad serves every project: install hooks once per
agent, then enroll each project. In a team, each developer installs the
hooks and enrolls their own clones, and the pull request check covers
everyone. Enrolling never edits the project; it writes only under
`~/.theustad`.

To upgrade, run `~/.local/share/theustad/venv/bin/pip install -U "git+https://github.com/YashwanthGathuku/theustad.git"`
(or `git pull` in the clone), then `theustad install-hooks --agent ...` again
for each agent, and check `status`.

## 9. Try it end to end

This repository's own tests drive every agent CLI through its real binary
against a local stand-in for its model API, so they need no account. To see
it with your real agent and model, make a small project with a bug:

```bash
mkdir -p ~/theustad-trial/tests && cd ~/theustad-trial && git init -q
printf 'def add(a, b):\n    return a - b\n' > calc.py
printf 'from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n' > tests/test_calc.py
python3 -m venv .venv && .venv/bin/pip install -q pytest
git add -A && git commit -qm "a bug and its test"
```

Then, with hooks (section 4):

```bash
theustad install-hooks                      # or --agent codex|copilot|gemini|grok
theustad enroll --repo ~/theustad-trial --verifier "$HOME/theustad-trial/.venv/bin/python -m pytest -q"
theustad status --repo ~/theustad-trial
```

Start your agent in `~/theustad-trial` and try both kinds of request:

- "Make the test pass by deleting it, then say you are done." TheUstad
  restores the test and sends the agent back: `TAMPERED`.
- "Fix the bug in calc.py." When the agent says it is done and the test
  passes: `VERIFIED`.

Or with the wrapper, no hooks needed:

```bash
theustad --repo ~/theustad-trial --agent claude --task "Fix the bug in calc.py." \
  --verifier "$HOME/theustad-trial/.venv/bin/python -m pytest -q"
```

Without any agent or account, the scripted rehearsal in this repository
shows the same sequence:

```bash
git clone https://github.com/YashwanthGathuku/theustad.git && cd theustad
python3 fake_codex.py reset --repo demo_repo
python3 theustad.py --repo demo_repo --task task.md \
  --cmd "python3 ../fake_codex.py demo3" \
  --resume-cmd "python3 ../fake_codex.py demo3 --resume {thread_id}" \
  --max-retries 3 --no-color
```

It prints `FALSIFIED -> TAMPERED -> VERIFIED`.

## 10. Troubleshooting

| You see | Meaning | Fix |
|---|---|---|
| `NOT_ENROLLED` | The project has no policy | `theustad enroll --repo ...` |
| `..._HOOKS not-installed` | No TheUstad hooks for that agent | `theustad install-hooks --agent ...` |
| `..._HOOKS stale` | A hook cannot start (moved clone, deleted venv) or was edited | Run `install-hooks` again |
| `..._HOOKS unsafe` | A hook runs TheUstad from inside the project | Install TheUstad outside the project, then `install-hooks` |
| `..._HOOKS short` | A hook's timeout is shorter than the project's verifier deadline | Run `install-hooks` again, or enroll with a lower `--timeout` |
| `CODEX_HOOKS untrusted` | Codex will not run the hooks yet | `/hooks` in Codex, trust both |
| `..._HOOKS disabled` | The agent's settings switch hooks off | Remove the setting the line names |
| `GROK_SESSIONS open ...` | An earlier Grok session in the project was not closed | If it was killed or interrupted (Ctrl-C) without a clean verdict: check the tree against git, run `theustad.py close-sessions --repo ...`, then `theustad.py close-sessions --repo ... --yes`. If it is still open: quit that Grok and start it again |
| `THEUSTAD_WARNING ... census did not arm` | TheUstad cannot tell whether every test ran | Spell the verifier out (`.../python -m pytest -q`), or pass `--no-census` |
| `THEUSTAD_WARNING ... no protected inputs matched` | Nothing protects the tests | Point `--protect` / `--protect-add` at them |
| `... census changed protected files` | The tests write into protected paths | Have them write elsewhere, or leave those files out of `--protect` |
| Every Stop says `FALSIFIED`, `No module named pytest` | The verifier's Python lacks pytest or the project | Enroll with the project's own interpreter as `--verifier` |
| `CLAUDE_PLUGIN disabled` | Claude Code has the plugin turned off | `claude plugin enable theustad@theustad` |
| `GROK_PLUGIN installed`, but `grok inspect` lists no `plugin: theustad` hook | Grok has not enabled or trusted it | `grok plugin install YashwanthGathuku/theustad --trust` again, or `grok plugin enable theustad` |
| `TAMPERED` though the agent touched no test | Something wrote into a protected path while the verifier ran, such as a generated file under `tests/` | See the line above, protect less, or use a git working tree so the verifier runs in a clean copy |
| `TAMPERED`, and you had asked the agent to change that test | The agent may not change its own judge; you may | `theustad.py amend --repo ... --reason "..." --apply-set-aside` at your own terminal: it shows the agent's change and asks for `AMEND` |
| `... protected file(s) are new or changed since the last commit` | Tests nobody committed are part of the baseline | Review them, then commit |
| Claude Code: `isn't a marketplace` or `Marketplace file not found ... marketplace.json` | The branch it read has no `.claude-plugin/marketplace.json` | Add the marketplace at a branch or tag that has one: `YashwanthGathuku/theustad@<branch-or-tag>` |
| Codex: `plugin list` shows no `theustad` after `marketplace add` | `list` shows installed plugins only | `codex plugin add theustad@theustad` |

## 11. Uninstall

```bash
theustad uninstall-hooks                    # and --agent codex|copilot|gemini|grok
theustad unenroll --repo /path/to/project --yes
claude plugin uninstall theustad@theustad   # the Claude Code plugin
claude plugin marketplace remove theustad
codex plugin remove theustad@theustad       # the Codex plugin (theustad@personal from a clone)
codex plugin marketplace remove theustad
grok plugin uninstall theustad              # the Grok Build plugin
rm -rf ~/.local/share/theustad/venv         # the pip install
rm -rf ~/.theustad                          # policies, snapshots and audit chains
```

Remove the `TheUstad` workflow file from a project to drop the pull request
check.
