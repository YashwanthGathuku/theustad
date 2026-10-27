# Use TheUstad with Grok Build

In hook mode TheUstad runs as two Grok Build hooks:

- **UserPromptSubmit** freezes the repository's protected tests and
  configuration outside the repository, and records which tests exist (the
  test census), the first time a session sends a prompt. Grok waits for this
  hook before the agent does anything.
- **Stop** fires when Grok finishes a turn. TheUstad checks the protected
  files and runs your fixed verifier. If the work is not really done, it
  blocks the stop: Grok sends TheUstad's verdict to the model and keeps
  working. A deleted or edited protected test is restored first.

Hooks only act in repositories you **enroll**. Everywhere else they return
immediately. Hook mode is experimental. The adapter was built from payloads
recorded from grok 1.0.52 and is tested against that binary (see
[Recorded behaviour](#recorded-behaviour)).

## 1. Install the hooks

TheUstad is in private beta. Join the waitlist at <WAITLIST_URL>; beta users get install instructions with their access.

```bash
# ~/theustad is your TheUstad beta install; its instructions come with beta access
python3 ~/theustad/theustad.py install-hooks --agent grok
```

This writes TheUstad's own hooks file, `~/.grok/hooks/theustad.json`, or
`$GROK_HOME/hooks/theustad.json` if you set `GROK_HOME`. Grok loads every
`.json` file in that directory as global hooks, which need no folder trust,
so nothing else of yours is edited. `uninstall-hooks --agent grok` removes
the file.

The handlers use the absolute path of the interpreter and of this install, and
run Python with `-E -s` so no `PYTHON*` variable decides what TheUstad
imports. Keep the install where it is, or run `install-hooks --agent grok`
again from the new location.

### Or install the Grok plugin

The plugin carries the same two hooks, so there is nothing to wire by hand.
Install it with the `grok plugin install ... --trust` command that comes with
your beta access. `--trust` is what lets Grok run a plugin's hooks; without it
Grok shows the source, warns, and installs nothing. Grok copies the plugin under
`~/.grok/installed-plugins/`, enables it in `~/.grok/config.toml`, and runs
its hooks with `GROK_PLUGIN_ROOT` set. They find a `python3` on your `PATH`
outside the project, as the Claude Code plugin does, so Python 3.10 or newer
must be installed outside it.

Check it with `grok inspect`, whose Hooks list should show
`inline  plugin: theustad`, and with `status` below, which prints
`GROK_PLUGIN installed-unverified`: Grok keeps whether it trusts and runs
the plugin to itself, so `grok inspect` is the check. If you also installed the hooks above, the plugin
stands down and they do the work, so a session is never judged twice.
Update with `grok plugin update theustad`; remove with
`grok plugin uninstall theustad`.

## 2. Enroll a repository

From your own terminal, not through Grok:

```bash
python3 ~/theustad/theustad.py enroll --repo /path/to/project \
  --verifier "/path/to/project-venv/bin/python -m pytest -q" --calibrate
```

Enrollment and its options are the same as for Claude Code; see
[the Claude Code guide](CLAUDE_CODE.md#2-enroll-a-repository). Then start a
new Grok session in the repository, interactive or with `-p`.

`status --repo PATH` tells you whether Grok will run the hooks:

- `GROK_HOOKS installed`: both hooks are there and can start
- `GROK_HOOKS stale`: a handler cannot start, or is not the handler
  `install-hooks` writes
- `GROK_HOOKS short`: a handler's timeout is below the repository's hook
  timeout; Grok gives a prompt hook that names none 30 seconds
- `GROK_HOOKS unsafe`: a handler runs TheUstad from inside that repository
- `GROK_PLUGIN installed-unverified`: Grok's plugin registry lists
  TheUstad's Grok plugin. Whether Grok trusts and runs it is Grok's to say:
  `grok inspect` lists `inline  plugin: theustad` under Hooks when it does
- `GROK_PLUGIN short`: the plugin manifest's hook timeout is below the
  repository's hook timeout. The plugin then holds every prompt and stop in
  that repository with a message saying so, rather than let Grok kill the
  verifier mid-run; enroll with a lower `--hook-timeout`, or install the
  Grok hooks, which carry the enrolled timeout

## What a session looks like

| Grok's last reply | Verifier | Result |
|---|---|---|
| Claims completion | passes, census intact | Stop allowed; `VERIFIED` in the audit chain |
| No claim | passes | Stop allowed; `PASS_NO_CLAIM`, which is not `VERIFIED` |
| Claims completion | fails | Stop blocked; Grok gets the failing output |
| Anything | protected file changed | Stop blocked; file restored; `TAMPERED` |
| Blocked too often | | `RETRY_EXHAUSTED`; never reported as `VERIFIED` |

`verify-chain --repo PATH --vendor grok` checks a session's audit chain.

## Recorded behaviour

These were observed with grok 1.0.52, in prompt mode and in its terminal UI,
against a local stand-in for a chat completions API.
`tests/test_grok_live.py` repeats them when `grok` is installed, and they
were rechecked with grok 1.0.70.

- **grok 1.0.70 and `/clear`.** A `/clear` still opens a session with a new
  id, fires `SessionStart` for it, and leaves the earlier session open (its
  `SessionEnd` and closing `Stop` come only when Grok quits). The first
  prompt after it still fires `UserPromptSubmit`, which TheUstad holds back
  while the earlier session is open, so no new baseline is taken, even over a
  tree changed after the last verdict. What 1.0.70 changed is its terminal
  UI: it asks whether to trust the folder before opening any session, and
  draws nothing on a 0x0 terminal. The live test now sizes its terminal and
  answers that question; before, the first typed line was consumed as the
  answer.

- **Grok does not wait for `SessionStart`.** With a five-second
  `SessionStart` hook, the turn's first model request went out before the
  hook had even started. A baseline taken there races the agent, so
  TheUstad installs no `SessionStart` handler. **It waits for
  `UserPromptSubmit`**: with a five-second hook there, no model request went
  out until it finished. The live test's stand-in answers at once and
  deletes a protected test with its first answer, and the stop is still
  `TAMPERED`.
- A Stop blocks on exit 2 with the reason on stderr. Grok sends the reason to
  the model and ends the turn itself after eight blocks.
- When a session closes, Grok fires one more Stop, which it ignores.
  TheUstad lets it through without running the tests again, and records that
  the session ended.
- **`/clear` and `/new` look like a fresh start.** Grok gives the new session
  a new id, as it does a fresh one, and keeps the earlier session open until
  it quits. A baseline taken then would take the repository as the earlier
  session left it, and code that session changed can already keep protected
  tests from running. So while an earlier Grok session in the repository has
  not been closed, TheUstad takes no new baseline and holds the new
  session's prompts back. Quit Grok and start it again.
- **Grok closes its sessions when it is interrupted.** In prompt mode and in
  the terminal UI, quitting, `SIGINT` (Ctrl-C), `SIGTERM` and `SIGHUP` all
  make Grok send its closing Stop, which TheUstad records. `SIGKILL` sends
  nothing, and a killed Grok cannot be told from one still running, so its
  session stays open. When no Grok is running in the repository, look at
  what the session left (`git status`), then close it from your own
  terminal:

  ```bash
  python3 ~/theustad/theustad.py close-sessions --repo /path/to/project --yes
  ```

  Without `--yes` it lists the open sessions and the protected files each
  has changed since its baseline.
- **In prompt mode a held prompt is silent.** `grok -p` prints nothing and
  exits 0 when a hook holds its prompt back. `status --repo PATH` names the
  sessions holding it, on a `GROK_SESSIONS open` line.
- **Grok also runs `~/.claude/settings.json` hooks**, so TheUstad's Claude
  Code hooks see Grok sessions too. They never take a baseline for one.
  Where nothing is enrolled they let Grok through. In an enrolled repository
  they stand down for these hooks, or hold the stop until you install them.

## Limits

- **Same-user boundary.** The policy and snapshots live outside the
  repository, but a process running as you can still edit them, and that
  includes `~/.grok`.
- **Switching the hooks off.** An organisation that allows only managed hooks
  (`allow_managed_hooks_only`) stops TheUstad's, and so does an entry for
  them in `~/.grok/disabled-hooks`; `status` sees neither. Use
  [the CI check](CI.md) as the backstop that does not depend on the session.
- **One open Grok per repository.** A second Grok Build started in an
  enrolled repository while another has a session open there, in either
  mode, is held back the same way as a `/clear`, which it cannot be told
  apart from.
- **POSIX.** Hook mode is supported on Linux, macOS and WSL 2.
