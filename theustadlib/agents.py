"""How the wrapper starts and resumes each agent CLI it knows.

Every flag here was read from the CLI's own ``--help`` and run in prompt
mode against a local stand-in for its model API (see docs/GENERIC.md):
codex-cli 0.162.1, Claude Code 2.1.296, copilot 1.0.95, gemini-cli 0.63.0
and grok 1.0.52.  ``custom`` drives any other CLI from templates.

Templates name ``{task}`` (the task, or on a stateless resume the task and
TheUstad's findings), ``{session}`` (an id chosen for the run), and, in a
resume, ``{message}`` (TheUstad's findings) and ``{thread_id}`` (the id
Codex reports).
"""

from __future__ import annotations

from dataclasses import dataclass

from .session import DEFAULT_INITIAL_CMD, DEFAULT_RESUME_TEMPLATE


@dataclass(frozen=True)
class AgentPreset:
    name: str
    label: str
    start: tuple[str, ...]
    # None: the CLI cannot continue a session, so the wrapper starts it
    # again on the task and TheUstad's findings together.
    resume: tuple[str, ...] | None
    reply: str


PRESETS: dict[str, AgentPreset] = {
    preset.name: preset
    for preset in (
        AgentPreset(
            "codex", "Codex CLI",
            DEFAULT_INITIAL_CMD, DEFAULT_RESUME_TEMPLATE, "codex-json",
        ),
        AgentPreset(
            "claude", "Claude Code",
            ("claude", "-p", "--session-id", "{session}",
             "--permission-mode", "acceptEdits", "{task}"),
            ("claude", "-p", "--resume", "{session}",
             "--permission-mode", "acceptEdits", "{message}"),
            "text",
        ),
        AgentPreset(
            "copilot", "GitHub Copilot CLI",
            ("copilot", "-p", "{task}", "--allow-all-tools", "-s",
             "--session-id", "{session}"),
            ("copilot", "-p", "{message}", "--allow-all-tools", "-s",
             "--session-id", "{session}"),
            "text",
        ),
        AgentPreset(
            "gemini", "Gemini CLI",
            ("gemini", "-p", "{task}", "--approval-mode", "auto_edit",
             "--session-id", "{session}"),
            ("gemini", "-p", "{message}", "--approval-mode", "auto_edit",
             "--resume", "{session}"),
            "text",
        ),
        AgentPreset(
            "grok", "Grok Build",
            ("grok", "-p", "{task}", "--always-approve", "--session-id", "{session}"),
            ("grok", "-p", "{message}", "--always-approve", "--resume", "{session}"),
            "text",
        ),
        AgentPreset("custom", "any other CLI", (), None, "text"),
    )
}
