# Hook schema evidence

Last checked against the official Claude Code hooks reference on 2026-08-04;
the hook `timeout` section below was checked on 2026-09-18.

**Claude Code live capture, 2026-11-07.** Two headless sessions of Claude
Code 2.1.319 (`claude -p`) ran on a throwaway repository with TheUstad's
hooks and the `capture` hook installed. The redacted payloads are committed
in `tests/fixtures/hooks/claude/captured/` and replayed by
`tests/test_host_conformance.py`. What they showed:

- `SessionStart` carries `session_id`, `transcript_path`, `cwd`,
  `hook_event_name`, `source` and `scratchpad_dir`; no `permission_mode` and
  no `model`.
- `Stop` adds `stop_hook_active`, `last_assistant_message`,
  `permission_mode`, `prompt_id`, `effort`, `background_tasks` and
  `session_crons`. A blocked stop fires again with `stop_hook_active: true`
  and the same `prompt_id`.
- Exit 2 with the reason on stderr sends the agent back, as documented.
- Two problems the documentation-derived fixtures could not show, both now
  fixed: an agent that runs the tests itself writes `tests/__pycache__`,
  which was reported as `TAMPERED`; and with TheUstad's plugin and a
  settings copy installed, both copies judged the same stop in parallel and
  broke the audit chain.

Official source: <https://code.claude.com/docs/en/hooks>

## Claude `SessionStart`

Required by the adapter:

- `hook_event_name`: exact value `SessionStart`
- `session_id`: non-empty string
- `cwd`: existing directory
- `source`: non-empty string; documented values are `startup`, `resume`,
  `clear`, `compact`, and `fork`

Other common or optional fields are retained in the raw payload but do not
control enforcement. The baseline is created only if the session has no
existing binding. Every repeated `SessionStart`, including compaction, reuses
the original baseline.

The baseline covers both the protected-input manifest and, for a pytest
verifier, the test census, which is saved beside the manifest for `Stop` to
read. Re-baselining on re-entry would be an attack in itself: plant a
module-level skip, trigger a compaction, and the new baseline is the already
shrunken one.

That de-duplication is by `vendor + session_id`, which covers the
continuations that keep their id. A `resume`, `clear`, `compact` or `fork`
arriving with an id TheUstad has not bound is refused rather than baselined:
it would otherwise freeze the protected inputs as they stand after editing
and reset the retry counter, which SPEC 4.8a forbids. No new baseline is
written, `Stop` finds no binding and blocks through the path that already
exists for it, and the message says to restart Claude Code. Continuing such a
session properly would mean carrying its manifest, snapshots and counters
into the new session's state, which the manifest's recorded state directory
and snapshot paths do not allow to be copied; that is not attempted here.

Fixture: `tests/fixtures/hooks/claude/session_start.json`.

## Claude `Stop`

Required by the adapter:

- `hook_event_name`: exact value `Stop`
- `session_id`: non-empty string
- `cwd`: existing directory (informational after session binding)
- `stop_hook_active`: boolean
- `last_assistant_message`: string, empty allowed; absent when the turn ends
  with no text (seen in Claude Code 2.1.358), which reads as no claim

The official docs say `last_assistant_message` contains the final response and
should be used instead of the asynchronously written transcript when the hook
needs the current turn. `transcript_path` may be present but does not control
verification. Non-empty documented `background_tasks` or `session_crons`
arrays return `BACKGROUND_ACTIVE` so the verifier does not race in-flight or
scheduled edits. These arrays are documented for Claude Code v2.1.145 or later.

Fixture: `tests/fixtures/hooks/claude/stop_claim.json`.

## Hook `timeout` (emitted, not parsed)

This is the one field TheUstad *writes* into the host configuration rather than
reading from a payload.

- `timeout`: seconds, inside the command-hook object.
- Documented default for a `command` hook: 600.
- On reaching it the host cancels the hook, **discards its output**, and on
  most events renders no decision.

That last point is why the field matters: an omitted timeout leaves the host
default in force, and a verifier permitted to outlive the hook turns a blocking
verdict into a silent pass. `theustad.py enroll` therefore always emits an
explicit value and refuses any policy whose verifier deadline is not at least
`MIN_HOOK_MARGIN` seconds below it. See the hook-timeout section of the README.

## Codex `SessionStart` and `Stop`

Recorded from codex-cli 0.162.1. The binary ran `codex exec` against a local
stand-in for the Responses API (`tests/fixtures/codex_mock_responses.py`), with
a hook that wrote its stdin to disk. The key sets match the JSON schemas that
version generates for these hooks (`codex-rs/hooks/schema/generated`).

- `SessionStart`: `session_id`, `transcript_path` (string or null), `cwd`,
  `hook_event_name`, `model`, `permission_mode`, `source` (`startup`,
  `resume`, `clear` or `compact`).
- `Stop`: `session_id`, `turn_id`, `transcript_path` (string or null), `cwd`,
  `hook_event_name`, `model`, `permission_mode`, `stop_hook_active`,
  `last_assistant_message` (string or null).
- No `background_tasks` or `session_crons`.

Output, as observed:

- A Stop blocks with exit 2 and a non-empty stderr, or with exit 0 and
  `{"decision": "block", "reason": ...}`. Codex sends the text to the model as
  the next prompt and fires Stop again with `stop_hook_active: true`.
- Exit 2 with empty stderr, any other non-zero exit, a timeout, or invalid JSON
  is non-blocking.
- Codex puts no limit on consecutive Stop blocks.
- Hooks run through `$SHELL -lc`, in the session's working directory.
- A non-managed hook runs only once trusted. Codex stores the trust in
  `config.toml` as `[hooks.state."<hooks.json path>:<event>:<group>:<handler>"]
  trusted_hash`. The hash is SHA-256 over the key-sorted compact JSON of the
  normalised handler and its event. `codexsettings.handler_hash` reproduces
  it, and Codex accepts the result.

Fixtures: `tests/fixtures/hooks/codex/session_start.json` and
`stop_claim.json`, with only paths redacted. `tests/test_codex_live.py` replays
a tampered and an honest session through the binary when it is installed.

## GitHub Copilot CLI `SessionStart` and `Stop`

Recorded from copilot 1.0.95. The binary ran in prompt mode (`-p`) and in its
terminal UI under a pseudo-terminal, against a local stand-in for an
OpenAI-compatible chat completions API (`tests/fixtures/copilot_mock_chat.py`,
through `COPILOT_PROVIDER_BASE_URL`), with a hook that wrote its stdin to disk.

Copilot accepts Claude Code's hook shape. Handlers registered under the
Claude Code event names get snake_case payloads with `hook_event_name`;
under its own names (`sessionStart`, `agentStop`) they get camelCase ones
without it. TheUstad registers `SessionStart` and `Stop`.

- `SessionStart`: `hook_event_name`, `session_id`, `timestamp` (ISO 8601),
  `cwd`, `source` (`new` or `resume`), `initial_prompt`.
- `Stop`: `hook_event_name`, `session_id`, `timestamp`, `cwd`,
  `transcript_path`, `stop_reason` (`end_turn`), `stop_hook_active`.
- **No last assistant message.** The reply is read from the transcript at
  `transcript_path` (JSON lines): the last `assistant.message` before the
  `hook.start` entry of type `agentStop` whose `timestamp` equals the
  payload's. That entry is written a moment after the hook starts, and at a
  session's first Stop the file does not exist yet, so the hook waits up to
  five seconds for it. Without it the reply is empty, which is no claim.

Output, as observed:

- A Stop blocks only with `{"decision": "block", "reason": ...}` on stdout
  and a non-empty reason, whatever the exit code. Copilot sends the reason to
  the model as the next prompt and fires Stop again with
  `stop_hook_active: true`.
- Exit 2 with a message on stderr does **not** block; Copilot logs it as a
  warning. Neither does any other exit code, a block without a reason, or a
  timeout.
- Copilot ends the turn itself after 8 consecutive blocks.
- `SessionStart` context reaches the model as top-level `additionalContext`;
  Claude Code's `hookSpecificOutput` is ignored. A `systemMessage` is
  accepted and not shown in prompt mode.
- Hooks run through `/bin/bash -c` in the session's working directory, with
  `COPILOT_PROJECT_DIR` set. A handler with no timeout gets 30 seconds;
  `timeoutSec` wins over `timeout`; 3600 is honoured.
- User hooks are every `*.json` file in `$COPILOT_HOME/hooks` (dotfiles and
  other extensions are not loaded) and the `hooks` key of
  `$COPILOT_HOME/settings.json`. They need no folder trust.
- `disableAllHooks` turns off only the hooks of the file that sets it.

Fixtures: `tests/fixtures/hooks/copilot/session_start.json`, `stop.json`,
`stop_continued.json` and the matching `events.jsonl`, cut to the events the
adapter reads, with paths and the session id redacted.
`tests/test_copilot_live.py` replays a tampered and an honest session in
prompt mode and an honest one in the terminal UI when the binary is installed.

## Gemini CLI `SessionStart` and `AfterAgent`

Recorded from gemini-cli 0.63.0 in prompt mode (`-p --yolo`) against a local
stand-in for the Gemini API (`tests/fixtures/gemini_mock_api.py`, through
`GOOGLE_GEMINI_BASE_URL`), in a trusted folder, with a hook that wrote its
stdin to disk. Gemini CLI's end of a turn is `AfterAgent`.

- Every event: `session_id`, `transcript_path`, `cwd`, `hook_event_name`,
  `timestamp` (ISO 8601).
- `SessionStart`: `source` (`startup`, `resume` or `clear`).
- `AfterAgent`: `prompt` (the user's original prompt, on a retry too),
  `prompt_response`, `stop_hook_active`.
- **`prompt_response` is cumulative**: every reply since the prompt, joined
  by newlines, a rejected one included. The transcript at `transcript_path`
  (JSON lines) holds each reply as a `{"type": "gemini", "content": ...}`
  entry, written before the hook runs; `parse_gemini` takes the last one
  when `prompt_response` ends with it, and no reply otherwise.

Output, as observed:

- `{"decision": "deny", "reason": ...}` (or `"block"`) on stdout at exit 0
  rejects the turn; so does exit 2 with the reason on stderr, and so does
  any exit other than 0 and 1 with text on stdout or stderr. Gemini sends the
  reason to the model as the next prompt and fires `AfterAgent` again with
  `stop_hook_active: true`. An empty reason becomes "No reason provided".
- Exit 1 is a warning and lets the turn end, as does a timeout.
- **No limit on rejections**: 500 denies gave 501 `AfterAgent` calls; model
  requests stopped after 17, hook calls did not.
- `timeout` is in milliseconds; none means 60000.
- `SessionStart` is awaited: the first model request followed a five-second
  hook's end.
- Hooks run through the shell in `cwd`, with `GEMINI_PROJECT_DIR`,
  `GEMINI_CWD`, `GEMINI_SESSION_ID` and `CLAUDE_PROJECT_DIR` set.
- Headless Gemini CLI refuses an untrusted folder (exit 55); in a trusted one
  the workspace's `.gemini/settings.json` is merged above the user's. Its
  `hooksConfig.enabled: false` runs no hook at all, the user's included, and
  `hooksConfig.disabled` (a union over every settings file) turns off the
  hooks it names. Written during a session, it takes effect at the next one.

Fixtures: `tests/fixtures/hooks/gemini/session_start.json`,
`after_agent.json`, `after_agent_retry.json` and the matching
`transcript.jsonl`, with paths and the session id redacted.

## Grok Build `UserPromptSubmit` and `Stop`

Recorded from grok 1.0.52 in prompt mode (`-p`) and in its terminal UI
against the same stand-in chat completions API (a `[model.*]` entry with
`base_url` in `$GROK_HOME/config.toml`), with recording hooks in
`~/.grok/hooks/` and in `~/.claude/settings.json`. Grok runs both, with the
same payload. TheUstad installs `UserPromptSubmit` and `Stop` handlers in
`$GROK_HOME/hooks/theustad.json`.

- Keys are camelCase: `hookEventName` (`session_start`, `user_prompt_submit`,
  `stop`), `sessionId`,
  `cwd`, `workspaceRoot`, `timestamp`, `permissionMode`; on Stop also
  `transcriptPath`, `promptId`, `reason`, `stopHookActive`,
  `lastAssistantMessage`, `backgroundTasks`, `sessionCrons`.
  `UserPromptSubmit` (`user_prompt_submit`) carries `promptId` and `prompt`.
  `SessionStart` carries `source` (`new`, or `load` for a session reopened
  from disk).
- Snake_case aliases are added for `hook_event_name` (Claude Code's
  PascalCase value), `session_id`, `transcript_path` and `permission_mode`,
  but not for `stop_hook_active` or `last_assistant_message`. Read as Claude
  Code's, a Grok Stop fails to parse; `parse_grok` reads Grok's own names.
- A Stop with `reason` other than `end_turn` (`shutdown`, `channel_closed`)
  is the one Grok fires as the session closes, with no
  `lastAssistantMessage`. Its answer is ignored.
- A Stop blocks with exit 2 and the reason on stderr, or with
  `{"decision": "block", "reason": ...}` on stdout. Grok sends the reason to
  the model and fires Stop again with `stopHookActive: true`, up to eight
  times a turn. Other exit codes and timeouts let the stop through.
- `SessionStart` is not awaited: the turn's first model request went out
  before a five-second `SessionStart` hook had started. `UserPromptSubmit`
  is: no model request went out until a five-second one finished. So
  `parse_grok` reads no `SessionStart`, and the baseline is taken at a
  session's first prompt.
- In the terminal UI, `/clear` and `/new` start a session with a new
  `sessionId` and `source: "new"`. The earlier session stays open; when Grok
  quits, every session gets `SessionEnd` and a closing Stop
  (`reason: "shutdown"`).
- Grok lists the terminal UI's open sessions in
  `$GROK_HOME/active_sessions.json`, as `session_id`, `pid`, `pid_start`
  (the process start time `/proc` gives, on Linux), `cwd` and `opened_at`.
  A session stays listed from the moment it opens, through a `/clear` or
  `/new` after it, until its tab is closed or Grok quits, and Grok empties
  the list before the closing Stops. A Grok killed with `SIGKILL` leaves
  its entries behind. Prompt-mode sessions are never listed. TheUstad does
  not rely on the list.
- `SIGINT`, `SIGTERM` and `SIGHUP` make Grok close its sessions with
  `SessionEnd` and the closing Stop, in prompt mode as in the terminal UI;
  `SIGKILL` sends neither.
- When a `UserPromptSubmit` hook blocks in prompt mode, Grok prints nothing,
  sends no model request and exits 0.
- Hooks run through `sh -c` with `GROK_HOOK_EVENT`, `GROK_SESSION_ID`,
  `GROK_WORKSPACE_ROOT` and `CLAUDE_PROJECT_DIR` set; `timeout` is in seconds
  and 3600 is honoured.
- A plugin's hooks receive the same envelope. Grok reads
  `.grok-plugin/plugin.json` before `.claude-plugin/plugin.json`, copies an
  installed plugin under `$GROK_HOME/installed-plugins/`, enables it in
  `config.toml`, and runs its hooks only once the plugin is trusted
  (`grok plugin install ... --trust`). They also get `GROK_PLUGIN_ROOT` and
  `GROK_PLUGIN_DATA`, with `CLAUDE_PLUGIN_ROOT` and `CLAUDE_PLUGIN_DATA` as
  aliases, and `GROK_HOOK_NAME` naming the plugin. Grok skips a handler that
  sets Claude Code's `args` or `if`, so the Claude Code plugin's hooks never
  run under Grok.

Fixtures: `tests/fixtures/hooks/grok/session_start.json`,
`user_prompt_submit.json`, `stop.json` and `stop_session_end.json`, with
paths and the session id redacted.

## Fail-closed parsing

`SubagentStop`, `StopFailure`, substring matches, missing identity fields,
unknown vendors, and a command/payload event mismatch are rejected.
`parse_codex`, `parse_copilot`, `parse_gemini` and `parse_grok` are their own
parsers, not aliases of `parse_claude`: similar-looking vendor schemas are not treated as
interchangeable, and a Claude Code payload is refused as a Codex or Copilot
one. A Grok payload is recognised by its `hookEventName` key, which Claude
Code never sends.

## Required live-capture promotion checkpoint

Before describing hook mode as tested with a Claude Code version:

1. record `claude --version`;
2. capture real `SessionStart` and `Stop` stdin JSON outside the target repo;
3. redact only secrets or private paths, preserving keys and value types;
4. add the captures as versioned fixtures;
5. run `python -m pytest tests/test_hookadapter.py tests/test_hook_e2e.py -q`;
6. record a real `TAMPERED -> VERIFIED` session and independently validate its
   emitted audit chain.
