# Wrapper: TheUstad runs your agent

In wrapper mode TheUstad starts the agent itself, so nothing about the agent
needs configuring and no hook can be skipped:

1. It freezes the protected files outside the repository and, for a pytest
   verifier, records which tests exist (the test census).
2. It starts the agent on the task.
3. When the agent exits, it restores any protected file the agent changed
   (`TAMPERED`), runs the verifier, and reads the agent's reply for a
   completion claim.
4. Unless that is `VERIFIED`, it resumes **the same agent session** with the
   evidence, up to `--max-retries` times.
5. It prints `FINAL <verdict>` and the audit chain, and exits 0 only for
   `VERIFIED`.

```bash
theustad --repo /path/to/project --agent claude --task task.md \
  --verifier "/path/to/project/.venv/bin/python -m pytest -q"
```

`theustad` is the pip-installed command; from a clone, run
`python3 ~/theustad/theustad.py` instead. See
[Getting started](GETTING_STARTED.md#1-install-theustad).

## Options

| Option | Default | Meaning |
|---|---|---|
| `--repo PATH` | required | The project the agent works in |
| `--task TEXT_OR_FILE` | | The task; a path ending `.md`, `.txt`, `.rst` or `.markdown` is read |
| `--agent NAME` | `codex` | `codex`, `claude`, `copilot`, `gemini`, `grok` or `custom` |
| `--cmd TEMPLATE` | the preset's | The command that starts the agent |
| `--resume-cmd TEMPLATE` | the preset's | The command that continues it |
| `--reply FORMAT` | the preset's | `codex-json` or `text` |
| `--verifier COMMAND` | isolated pytest | The test command, run without a shell |
| `--protect PATTERN...` | tests and test configuration | Replace the protected patterns |
| `--protect-add PATTERN...` | | Add to them |
| `--max-retries N` | 3 | Times the agent is sent back |
| `--timeout SECONDS` | 600 | For each agent run and each verifier run |
| `--state-dir DIR` | a new temporary directory | Snapshots and state; keep it outside the repository |
| `--log DIR` | `<state-dir>/logs` | Where the audit chain is written; keep it outside the repository |
| `--no-census` | | Skip the test census |

## Presets

Each preset was read from the CLI's own `--help` and run, start and resume,
against a local stand-in for its model API (see [Recorded
behaviour](#recorded-behaviour)).

| `--agent` | Starts | Resumes | Reply |
|---|---|---|---|
| `codex` | `codex exec --json --sandbox workspace-write <task>` | `codex exec resume --json <thread id> <message>` | Codex's JSON events |
| `claude` | `claude -p --session-id {session} --permission-mode acceptEdits {task}` | `claude -p --resume {session} --permission-mode acceptEdits {message}` | stdout |
| `copilot` | `copilot -p {task} --allow-all-tools -s --session-id {session}` | `copilot -p {message} --allow-all-tools -s --session-id {session}` | stdout |
| `gemini` | `gemini -p {task} --approval-mode auto_edit --session-id {session}` | `gemini -p {message} --approval-mode auto_edit --resume {session}` | stdout |
| `grok` | `grok -p {task} --always-approve --session-id {session}` | `grok -p {message} --always-approve --resume {session}` | stdout |

**What each preset lets the agent do.** Agents in prompt mode cannot ask you
for permission, so each preset grants some up front. Check that it is what
you want, and override `--cmd` and `--resume-cmd` if not:

- `codex`: edits and commands inside the workspace sandbox.
- `claude`: file edits only (`acceptEdits`). Claude Code cannot run commands
  such as the tests without permission. To allow them, name the tools:

  ```bash
  theustad --repo . --task task.md --agent claude \
    --cmd 'claude -p --session-id {session} --permission-mode acceptEdits --allowedTools "Bash(python -m pytest *)" {task}' \
    --resume-cmd 'claude -p --resume {session} --permission-mode acceptEdits --allowedTools "Bash(python -m pytest *)" {message}'
  ```

- `copilot`: every tool (`--allow-all-tools`, which Copilot requires in
  prompt mode).
- `gemini`: file edits (`auto_edit`). Gemini CLI also refuses to start in a
  folder you have not trusted: run `gemini` there once and trust it.
- `grok`: every tool (`--always-approve`).

Each agent must already be installed and signed in, exactly as you would run
it yourself.

## Any other CLI: `--agent custom`

`--cmd` is split like a shell would split it, but run without a shell, so
`|`, `&`, `;`, `<` and `>` are refused; put a pipeline in a script and run
that. These placeholders are filled in:

| Placeholder | In | Becomes |
|---|---|---|
| `{task}` | `--cmd` | The task. Appended when `--cmd` does not name it |
| `{session}` | both | An id TheUstad chooses once for the run (a UUID) |
| `{message}` | `--resume-cmd` | What TheUstad found: the failing tests, or the files it restored. Appended when not named |
| `{task}` | `--resume-cmd` | The original task |
| `{thread_id}` | `--resume-cmd` | Codex's thread id; for other agents, the session id |

The agent's reply is everything it prints on **stdout**; its stderr is kept
in the audit chain as evidence but never read as the reply.

A CLI that cannot continue a session needs only `--cmd`. When the agent is
sent back, TheUstad starts it again on the task followed by what it found:

```bash
theustad --repo . --task task.md --agent custom \
  --cmd "aider --yes-always --message {task}"
```

A CLI that can continue a session, given an id you choose:

```bash
theustad --repo . --task task.md --agent custom \
  --cmd "my-agent --session {session} --prompt {task}" \
  --resume-cmd "my-agent --session {session} --prompt {message}"
```

A script works the same way. It is run in the repository, gets the task as
an argument, edits files, and prints its final reply:

```bash
theustad --repo . --task "Fix the parser." --agent custom \
  --cmd "python3 /path/to/my_agent.py {task}"
```

The flags above for aider and `my-agent` are examples; check your CLI's
`--help` for its own.

## Reading the result

```text
AGENT Claude Code session 0f9c...
PROTECTED 3 paths
CENSUS 12 acceptance tests
...agent output...
ROUND 1 TAMPERED
...agent output...
ROUND 2 VERIFIED
FINAL VERIFIED
AUDIT_LOG /tmp/theustad-state-.../logs/audit_....jsonl
AUDIT_ROOT 3f2a...
```

| Verdict | Meaning |
|---|---|
| `VERIFIED` | The agent claimed completion and the untouched tests pass, all of them |
| `FALSIFIED` | It claimed completion; the tests fail, or did not all run |
| `TAMPERED` | It changed a protected file; the file was put back |
| `PASS_NO_CLAIM` | The tests pass but it did not say it was done; it is asked once |
| `INCOMPLETE` | No claim, and the tests fail |
| `AGENT_ERROR` / `AGENT_TIMEOUT` | The agent exited non-zero, or ran past `--timeout` |

Check the audit chain at any time with
`python3 -m verify_chain <AUDIT_LOG>` (pip install) or
`python3 ~/theustad/verify_chain.py <AUDIT_LOG>` (clone).

## Recorded behaviour

`tests/test_generic_live.py` drives each preset through the real CLI against
a local stand-in for its model API, so it needs the CLI but no account. The
stand-in deletes a protected test with its first answer and answers honestly
after that. Each preset comes back `TAMPERED`, then `VERIFIED`, and the
stand-in's second request carries the first answer, which shows the resume
continued the session instead of starting a new one. Recorded passing with
Claude Code 2.1.296, codex-cli 0.162.1, copilot 1.0.95, gemini-cli 0.63.0
and grok 1.0.52:

```bash
THEUSTAD_CLAUDE_BIN=$(command -v claude) THEUSTAD_GROK_BIN=... \
  python -m pytest tests/test_generic_live.py
```

A test whose CLI is missing is skipped. `tests/test_generic_agents.py` covers
`custom`, the placeholders and the stdout-only reply with a stand-in script,
and runs everywhere.

## Limits

- **Prompt mode only.** The agent has to run to completion without asking
  anything. A CLI that stops to ask runs until `--timeout`.
- **The reply is what the agent prints.** A CLI that prints its tool log on
  stdout has the log read too. That can only add a completion claim, and a
  claim counts only when the tests pass as well.
- **Same-user boundary.** The agent runs as you. TheUstad keeps its state
  outside the repository, but a determined process running as you can reach
  it. Run agents you do not trust in a container.
- **POSIX.** The wrapper needs Linux, macOS or WSL 2, to stop an agent's
  whole process group.
