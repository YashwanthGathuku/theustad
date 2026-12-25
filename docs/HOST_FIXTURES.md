# Recording host payloads

TheUstad's adapters read what each host sends its hooks. The fixtures in
`tests/fixtures/hooks/` say where each one came from; this page is how to
record new ones, and where each host stands.

## Where each host stands

| Host | Baseline event | Judging event | How a block reaches the agent | Fixtures | Live replay test |
|---|---|---|---|---|---|
| Claude Code | `SessionStart` | `Stop` | exit 2, reason on stderr and as JSON `{"decision": "block", ...}` on stdout | recorded from Claude Code 2.1.319 (2026-11-07) | `tests/fixtures/hooks/claude/captured/`, replayed by `tests/test_host_conformance.py` |
| Codex | `SessionStart` | `Stop` | exit 2, reason on stderr (continuation prompt) | recorded from codex-cli 0.162.1 | `tests/test_codex_live.py` |
| GitHub Copilot CLI | `SessionStart` | `Stop` | JSON `{"decision": "block", "reason": ...}` on stdout | recorded from copilot 1.0.95 | `tests/test_copilot_live.py` |
| Gemini CLI | `SessionStart` | `AfterAgent` | exit 2, reason on stderr | recorded from gemini-cli 0.63.0 | `tests/test_gemini_live.py` |
| Grok Build | `UserPromptSubmit` | `Stop` | exit 2, reason on stderr | recorded from grok 1.0.52 | `tests/test_grok_live.py` |

The live tests run only where the host's binary is installed; they skip
elsewhere. `docs/HOOK_SCHEMAS.md` has the detail behind each row.

Plugin-installed and settings-installed hooks are separate rows of evidence:
Claude Code runs a plugin's hooks and the user's settings hooks
independently, and TheUstad's plugin copy defers to an installed settings copy
so a session is judged once. Record each way you install.

## Recording again

Hosts change their payloads between releases. Record again after a host
upgrade, the same way the committed captures were made.

## Recording Claude Code

1. Note the version: `claude --version`.
2. Add a capture hook beside TheUstad's own in `~/.claude/settings.json`
   (adjust the path to your clone):

   ```json
   {
     "hooks": {
       "SessionStart": [{"hooks": [{"type": "command",
         "command": "python3 /path/to/theustad.py capture claude SessionStart"}]}],
       "Stop": [{"hooks": [{"type": "command",
         "command": "python3 /path/to/theustad.py capture claude Stop"}]}]
     }
   }
   ```

   `capture` writes the payload and exits 0 with no output, so the session
   behaves as if it were not there.
3. Run one ordinary session in an enrolled repository: start it, ask for a
   small fix, let it stop. Then one with `/compact` or `/clear` if you want
   those sources covered.
4. The captures are in `$THEUSTAD_HOME/captures/claude/` (default
   `~/.theustad/captures/claude/`). Read them before committing: free text,
   session ids and your home directory are already masked, with every key
   and value type kept.
5. Copy them to `tests/fixtures/hooks/claude/captured/` and run
   `python -m pytest tests/test_host_conformance.py tests/test_hookadapter.py -q`.
   Every committed capture is replayed through its adapter.
6. Update the row above with the version and date, and remove the capture
   hook.

The same steps work for the other hosts with their own event names
(`capture codex Stop`, `capture gemini AfterAgent`, ...).

`--raw` keeps everything, including the assistant's text. Use it only for a
capture that stays on your machine.
