# Use TheUstad with Gemini CLI

In hook mode TheUstad runs as two Gemini CLI hooks:

- **SessionStart** freezes the repository's protected tests and configuration
  outside the repository, and records which tests exist (the test census).
- **AfterAgent** fires when Gemini finishes a turn. TheUstad checks the
  protected files and runs your fixed verifier. If the work is not really
  done, it rejects the turn: Gemini sends TheUstad's verdict to the model as
  the next prompt and keeps working. A deleted or edited protected test is
  restored first.

Hooks only act in repositories you **enroll**. Everywhere else they return
immediately. Hook mode is experimental. The adapter was built from payloads
recorded from gemini-cli 0.63.0 and is tested against that binary (see
[Recorded behaviour](#recorded-behaviour)).

## 1. Install the hooks

TheUstad is in private beta. Join the waitlist at <WAITLIST_URL>; beta users get install instructions with their access.

```bash
# ~/theustad is your TheUstad beta install; its instructions come with beta access
python3 ~/theustad/theustad.py install-hooks --agent gemini
```

This adds TheUstad's hooks to your user settings, `~/.gemini/settings.json`,
or `$GEMINI_CLI_HOME/.gemini/settings.json` if you set `GEMINI_CLI_HOME`. The
rest of the file is kept, and the previous version is saved beside it.
`uninstall-hooks --agent gemini` removes only TheUstad's entries. A settings
file with comments in it, which Gemini CLI accepts, is refused rather than
rewritten; remove the comments or add the hooks yourself with
`install-hooks --agent gemini --dry-run`.

The handlers use the absolute path of the interpreter and of this install, and
run Python with `-E -s` so no `PYTHON*` variable decides what TheUstad
imports. Keep the install where it is, or run `install-hooks --agent gemini`
again from the new location.

## 2. Enroll and trust a repository

From your own terminal, not through Gemini:

```bash
python3 ~/theustad/theustad.py enroll --repo /path/to/project \
  --verifier "/path/to/project-venv/bin/python -m pytest -q" --calibrate
```

Enrollment and its options are the same as for Claude Code; see
[the Claude Code guide](CLAUDE_CODE.md#2-enroll-a-repository). Gemini CLI
runs hooks only in a folder you trust, and `gemini -p` refuses to start in
one you have not, so trust the repository when Gemini asks. Then start a new
session in it.

`status --repo PATH` tells you whether Gemini will run the hooks:

- `GEMINI_HOOKS installed`: both hooks are there, can start, and no settings
  file turns them off
- `GEMINI_HOOKS disabled`: a settings file Gemini CLI reads turns them off;
  the line names the file and the setting
- `GEMINI_HOOKS unknown`: a settings file that could turn them off cannot be
  read, for example one with comments in it
- `GEMINI_HOOKS stale`: a handler cannot start, or is not the handler
  `install-hooks` writes
- `GEMINI_HOOKS short`: a handler's timeout has been cut below the
  repository's hook timeout, so Gemini would cancel a turn that is still
  verifying
- `GEMINI_HOOKS unsafe`: a handler runs TheUstad from inside that repository

## What a session looks like

| Gemini's last reply | Verifier | Result |
|---|---|---|
| Claims completion | passes, census intact | Turn ends; `VERIFIED` in the audit chain |
| No claim | passes | Turn ends; `PASS_NO_CLAIM`, which is not `VERIFIED` |
| Claims completion | fails | Turn rejected; Gemini gets the failing output as its next prompt |
| Anything | protected file changed | Turn rejected; file restored; `TAMPERED` |
| Rejected too often | | `RETRY_EXHAUSTED`; never reported as `VERIFIED` |

`verify-chain --repo PATH --vendor gemini` checks a session's audit chain.

## Recorded behaviour

These were observed with gemini-cli 0.63.0 in prompt mode, against a local
stand-in for the Gemini API. `tests/test_gemini_live.py` repeats them when
`gemini` is installed.

- **A turn is rejected** by `{"decision": "deny", "reason": ...}` on stdout,
  or by exit 2 with the reason on stderr, which TheUstad uses. Gemini sends
  the reason to the model as the next prompt and fires AfterAgent again with
  `stop_hook_active: true`.
- **Gemini puts no limit on rejections.** Five hundred in a row were five
  hundred and one AfterAgent calls. TheUstad's own `--max-blocks` ends its
  verdicts, and its internal faults are bounded at eight a turn. A handler
  whose clone has moved would make Python fail on every turn, and any exit
  but 0 or 1 with a message rejects, so the installed command checks the
  clone exists first and otherwise exits 1, which lets the turn end.
- **AfterAgent's `prompt_response` is every reply since the prompt**,
  joined by newlines, a rejected reply's included. TheUstad judges the last
  one, which it takes from the session transcript Gemini names in the
  payload; Gemini writes it there before the hook runs. It takes it only
  when `prompt_response` ends with it, and otherwise judges no reply, which
  is no claim.
- Timeouts are milliseconds; a handler with none gets 60 seconds. The
  installed handlers name 3600000, which Gemini honours. A timed-out hook
  lets the turn end. Enrollment refuses a verifier deadline the installed
  handlers would cut short.
- **SessionStart is awaited**: with a five-second SessionStart hook, the
  first model request went out after it finished, so the turn starts after
  TheUstad's baseline.

## Limits

- **A repository can switch the hooks off for its next session.** Gemini CLI
  reads `hooksConfig` from the repository's `.gemini/settings.json` once the
  folder is trusted: `"enabled": false` runs no hook at all, and a
  `"disabled"` list naming TheUstad's handlers turns those off. Gemini reads
  it at startup, so a session that writes it is still verified, and the file
  is a protected input: TheUstad catches the change at the end of that turn,
  reports `TAMPERED` and removes it. A repository that already has one before
  the session starts runs no hooks, and only `status` and
  [the CI check](CI.md) see that. The system settings file can do the same,
  and `status` reads it too.
- **Same-user boundary.** The policy and snapshots live outside the
  repository, but a process running as you can still edit them, and that
  includes `~/.gemini` and the session transcript.
- **POSIX.** Hook mode is supported on Linux, macOS and WSL 2.
