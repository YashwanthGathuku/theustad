# Use TheUstad with the GitHub Copilot CLI

In hook mode TheUstad runs as two Copilot CLI hooks:

- **SessionStart** freezes the repository's protected tests and configuration
  outside the repository, and records which tests exist (the test census).
- **Stop** fires when Copilot finishes a turn. TheUstad checks the protected
  files and runs your fixed verifier. If the work is not really done, it
  blocks the stop: Copilot sends TheUstad's verdict to the model as the next
  prompt and keeps working. A deleted or edited protected test is restored
  first.

Hooks only act in repositories you **enroll**. Everywhere else they return
immediately. Hook mode is experimental. The adapter was built from payloads
recorded from copilot 1.0.95 and is tested against that binary (see
[Recorded behaviour](#recorded-behaviour)).

## 1. Install the hooks

TheUstad is in private beta. Join the waitlist at <WAITLIST_URL>; beta users get install instructions with their access.

```bash
# ~/theustad is your TheUstad beta install; its instructions come with beta access
python3 ~/theustad/theustad.py install-hooks --agent copilot
```

This writes TheUstad's own hooks file, `~/.copilot/hooks/theustad.json`, or
`$COPILOT_HOME/hooks/theustad.json` if you set `COPILOT_HOME`. Copilot loads
every `.json` file in that directory as user-level hooks, so nothing else of
yours is edited, and a user hook needs no folder trust.

The handlers use the absolute path of the interpreter and of this install, and
run Python with `-E -s` so no `PYTHON*` variable decides what TheUstad
imports. Keep the install where it is, or run `install-hooks --agent copilot`
again from the new location. `uninstall-hooks --agent copilot` removes the file.

## 2. Enroll a repository

From your own terminal, not through Copilot:

```bash
python3 ~/theustad/theustad.py enroll --repo /path/to/project \
  --verifier "/path/to/project-venv/bin/python -m pytest -q" --calibrate
```

Enrollment and its options are the same as for Claude Code; see
[the Claude Code guide](CLAUDE_CODE.md#2-enroll-a-repository). Then start a
new Copilot session in the repository, interactive or with `-p`.

`status --repo PATH` tells you whether Copilot will run the hooks:

- `COPILOT_HOOKS installed`: both hooks are there and can start
- `COPILOT_HOOKS disabled`: the hooks file sets `disableAllHooks`
- `COPILOT_HOOKS stale`: a handler cannot start, or is not the handler
  `install-hooks` writes (a `timeoutSec` beside it is fine)
- `COPILOT_HOOKS unsafe`: a handler runs TheUstad from inside that repository
- `COPILOT_HOOKS short`: a handler's `timeoutSec` or `timeout`, or Copilot's
  30-second default when it names neither, is below the repository's hook
  timeout, so Copilot would cancel a Stop that is still verifying

## What a session looks like

| Copilot's last reply | Verifier | Result |
|---|---|---|
| Claims completion | passes, census intact | Stop allowed; `VERIFIED` in the audit chain |
| No claim | passes | Stop allowed; `PASS_NO_CLAIM`, which is not `VERIFIED` |
| Claims completion | fails | Stop blocked; Copilot gets the failing output as its next prompt |
| Anything | protected file changed | Stop blocked; file restored; `TAMPERED` |
| Blocked too often | | `RETRY_EXHAUSTED`; never reported as `VERIFIED` |

`verify-chain --repo PATH --vendor copilot` checks a session's audit chain.

## Recorded behaviour

These were observed with copilot 1.0.95, in prompt mode and in its terminal
UI, against a local stand-in for the model API.
`tests/test_copilot_live.py` repeats them when `copilot` is installed.

- **A Stop blocks only with JSON.** Copilot keeps the agent working only for
  `{"decision": "block", "reason": ...}` on stdout with a non-empty reason.
  Exit 2 with a message on stderr, which blocks in Claude Code and Codex, is
  only logged as a warning, so TheUstad answers Copilot in JSON, its own
  errors included.
- **Copilot sends no reply with Stop.** TheUstad reads it from the session
  transcript Copilot names in the payload: the last assistant message before
  this Stop's own entry. The entry lands a moment after the hook starts, so
  the hook waits up to five seconds for it, and never takes an earlier turn's
  reply instead.
- Copilot ends a turn itself after 8 consecutive blocks, and passes
  `stop_hook_active: true` on each one after the first.
- A handler with no timeout gets 30 seconds; the installed handlers name
  3600, which Copilot honours. Enrollment refuses a verifier deadline the
  installed handlers would cut short.
- `disableAllHooks` turns off only the hooks of the file that sets it. A
  repository's `.github/copilot/settings.json` cannot turn TheUstad's off;
  only TheUstad's own file can, and `status` reports it.
- A timed-out hook, or one that cannot start, lets the stop through. Check
  `status` after moving the clone.

## Limits

- **Same-user boundary.** The policy and snapshots live outside the
  repository, but a process running as you can still edit them, and that
  includes `~/.copilot` and the session transcript.
- **Repository hooks are the agent's to edit.** `.github/hooks/` lives in the
  repository. TheUstad installs user-level hooks only. Use
  [the CI check](CI.md) as the backstop that does not depend on the session.
- **Organisation policy.** An enterprise policy that allows only managed
  hooks stops user hooks, TheUstad's included; `status` cannot see that.
- **Messages.** TheUstad's `SessionStart` warnings and `VERIFIED` notes go out
  as `systemMessage`, which prompt mode does not show. `status` and the audit
  chain are the record.
- **POSIX.** Hook mode is supported on Linux, macOS and WSL 2.
