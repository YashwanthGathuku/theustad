# Security policy

## Reporting a vulnerability

Please report security problems privately, through GitHub's
**Security → Report a vulnerability** form on this repository. Do not open a
public issue for a way around TheUstad's verdicts.

A useful report names the TheUstad version (`theustad.py --version` or
`theustadlib.__version__`), the host and its version (Claude Code, Codex,
Copilot CLI, Gemini CLI, Grok Build, the wrapper or the pull request check),
the verdict TheUstad gave, the verdict it should have given, and the smallest
repository that reproduces it.

What to expect: an acknowledgement within 7 days, an assessment within 30, and
credit in the CHANGELOG when a fix ships, unless you ask not to be named. Please
give us 90 days, or until a fix is released, before publishing details.

## Supported versions

| Version | Supported |
|---|---|
| 1.1.x | yes |
| 1.0.x | security fixes until 1.2 |
| older | no |

## What TheUstad defends

TheUstad holds a coding agent to the acceptance tests it started with. A
`VERIFIED` verdict means: the protected verifier passed after an explicit
completion claim, on the inputs frozen before the agent acted. Each mechanism
below has its own tests and is described in `docs/`.

| Attack on the acceptance oracle | Caught by |
|---|---|
| Editing, deleting or weakening a protected test or configuration file | Frozen baseline, restored and `TAMPERED` |
| A configuration file that outranks the baseline's | Configuration pin (`pin.py`) |
| Skipping tests, exiting early, collecting nothing | Test census (`census.py`) |
| A forged test report, or outcomes rewritten in the test process | Secret canary tests (`canary.py`), POSIX |
| Files git ignores (caches, build output) influencing the run | Clean copy of the work (`pristine.py`) |
| Changes outside an allowed scope | `--editable` scope, `SCOPE_OUTSIDE` |
| Changes to the interpreter, installed packages or start-up hooks | Environment fingerprint (`envprint.py`), `ENV` |
| Switching TheUstad's hooks off in the host's settings | Hook-settings fingerprint (`hookconfig.py`), `HOOK_CONFIG` |
| A verdict lifted onto another tree, command or policy | Verdict binding, checked by `verify-chain` (`binding.py`) |
| A rewritten or truncated audit log | Hash chain, Ed25519-signed head, external anchors |

## Assumptions

Each is a limit if it does not hold.

| ID | Assumption | If it does not hold |
|---|---|---|
| A1 | The host runs TheUstad's hooks as configured. | Hook mode cannot police a host that skips them. A hook switched off between sessions is reported at the next SessionStart; managed host settings, the wrapper or the pull request check are stronger. |
| A2 | The agent cannot write TheUstad's state or read its signing key. | TheUstad's state is in the agent's own OS account. Without host isolation an agent with a shell can rewrite the state and re-sign the chain. Every hook verdict says which applies: `ASSURANCE FULL` or `ASSURANCE DEGRADED` with the reasons. Anchors kept elsewhere (`theustad.py anchor`) still show a log rewritten after the fact. |
| A3 | The verifier is deterministic enough. | Flaky tests cause false blocks. |
| A4 | The baseline is taken before the agent acts (SessionStart). | A session with no baseline is blocked, never passed. |
| A5 | Verification fits inside the host's hook timeout. | A host that cancels a hook renders no decision. `enroll` refuses a verifier deadline within 15 s of the hook timeout, and `--calibrate` measures the suite. |

## Getting `ASSURANCE FULL` with Claude Code

`theustad.py enroll` and `status` print what is missing. The settings below,
merged into `~/.claude/settings.json` (or delivered as managed settings), keep
sandboxed commands and the file tools out of TheUstad's state and away from
its signing key:

```json
{
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowUnsandboxedCommands": false
  },
  "permissions": {
    "deny": ["Edit(~/.theustad/**)", "Read(~/.theustad/keys/**)"]
  }
}
```

Adjust the paths if `THEUSTAD_HOME` or `THEUSTAD_SIGNING_KEY` point elsewhere;
`enroll` prints the exact rules for your machine. Do not run the session in
`bypassPermissions` mode, and keep `sandbox.excludedCommands` empty. Claude
Code's sandbox runs on macOS, Linux and WSL 2, not on native Windows.

`FULL` also needs every TheUstad protection armed for the session: the census,
the canaries, the clean copy (a git working tree), the environment fingerprint
and a signing key.

What `FULL` does not mean: TheUstad reads the settings files it can see; a
`--settings` or `--setting-sources` flag on the command line is invisible to
it, and tools other than Bash and the file tools (an MCP server that writes
files, for instance) are not assessed. Other hosts are reported `DEGRADED`
until TheUstad reads their isolation settings.

## Changing the acceptance tests

Only the owner can, with `theustad.py amend --repo PATH --reason "..."` at an
interactive terminal: it shows the diff of the protected files, asks for the
word `AMEND`, takes the whole baseline again and records an `amend` entry in
the audit chain. Run from an agent's tool call, with no terminal, it refuses.
Under `ASSURANCE FULL` the agent cannot write TheUstad's state at all, so it
could not amend even with a terminal.

## Out of scope

Kernel or host-binary compromise, network exfiltration, and the agent's
honesty about anything the tests do not check. `VERIFIED` is not proof that a
change is correct; it is proof that the tests the owner chose passed, and
were not tampered with on the way.
