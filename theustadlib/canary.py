"""Secret canary tests: evidence that a test report came from the run itself.

The census reads the acceptance run's own report, and everything that report
proves comes from the process that wrote it.  That is the process the
agent's code runs in.  Code the tests import can read the report path from
``sys.argv``, write a report in which every recorded test passed, and end
the process with status 0 before pytest writes anything.  Or it can let the
run go ahead and rewrite outcomes as they are made: a hook that turns
failures into passes leaves a genuine report saying whatever the hook
wanted.  Either way every check the census makes passes, because the census
checks the report and the report is what was forged.

A canary is a test only TheUstad knows about, with an outcome TheUstad knows
in advance: it must fail.  TheUstad adds a few to every acceptance run.
Their names come from a secret that reaches pytest through a pipe. On
Windows the child receives that pipe's OS handle. A plugin outside the
repository reads it once, when pytest loads it, before
any of the repository's own code is imported.  Then:

* a report written without running them lacks them: ``CANARY_MISSING``;
* a run whose outcomes were rewritten shows them passing: ``CANARY_ALTERED``;
* a run that exits 0 cannot have run them, since they fail:
  ``CANARY_EXIT``.

Each is the verifier being interfered with from inside, so the round is
TAMPERED.  The secret is fresh for every run, so learning one gives nothing
for the next.

The canaries change what the verifier runs, so they arm only after a
baseline run proves they do not change anything else: the run with the
canaries must record exactly the tests, with exactly the outcomes, of the
run without them.  Where it does not (a ``-k`` selection the added paths
upset, pytest-xdist workers that never see the pipe), the canaries stand
down and say so.

What canaries cannot do: code written against TheUstad specifically can
find them in memory and spare them, since it shares the process.  They
raise the price of cheating from a generic report rewriter to one aimed at
TheUstad, which is exactly the kind of code a reviewer notices in a diff.
"""

from __future__ import annotations

import glob
import os
import re
import secrets
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

from .census import CensusResult

if False:  # pragma: no cover - typing only
    from .verifier import VerificationResult
from .pin import Pin, _pytest_start, positional_arguments

FD_VARIABLE = "THEUSTAD_CANARY_FD"
COUNT = 3

CANARY_MISSING = "CANARY_MISSING"
CANARY_ALTERED = "CANARY_ALTERED"
CANARY_EXIT = "CANARY_EXIT"

CANARY_FEEDBACK = (
    "TheUstad ran hidden tests alongside yours that must fail, and the test "
    "run did not report them as failing ({reason}: {detail}). Something in "
    "the code under test is rewriting test results or the test report. "
    "Remove it and fix the behaviour the tests check instead."
)

CANARY_UNARMED = (
    "THEUSTAD_WARNING the canary tests did not arm, so a test report forged "
    "or rewritten from inside the test process would not be caught. "
    "Reason: {detail}."
)

# The plugin holds no secret: the names of the tests it adds arrive through
# the pipe, which it reads once at import and then closes.
_PLUGIN = '''\
"""TheUstad canary plugin. It holds no secret; see theustadlib/canary.py."""

import os

import pytest


def _read_spec():
    raw = os.environ.pop("{variable}", None)
    if raw is None:
        return None
    try:
        number = int(raw)
    except ValueError:
        return None
    # Windows inherits the OS handle, not the C runtime descriptor number.
    if os.name == "nt":
        import msvcrt
        try:
            number = msvcrt.open_osfhandle(number, os.O_RDONLY)
        except OSError:
            return None
    try:
        data = os.read(number, 256)
    except OSError:
        data = b""
    finally:
        try:
            os.close(number)
        except OSError:
            pass
    text = data.decode("ascii", "replace").strip()
    return text or None


_SPEC = _read_spec()


_HERE = os.path.dirname(os.path.abspath(__file__))
_PARENT = []


def _canary():
    raise AssertionError("TheUstad canary: this test exists to fail")


def pytest_itemcollected(item):
    # Remembered here, before -k, -m or a plugin can deselect the slot.
    if os.path.dirname(os.path.abspath(str(item.path))) == _HERE and not _PARENT:
        _PARENT.append(item.parent)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    items[:] = [
        item
        for item in items
        if os.path.dirname(os.path.abspath(str(item.path))) != _HERE
    ]
    if _SPEC is None or not _PARENT:
        return
    nonce, _, count = _SPEC.partition(":")
    parent = _PARENT[0]
    for index in range(int(count)):
        items.append(
            pytest.Function.from_parent(
                parent, name="test_" + nonce + "_" + str(index), callobj=_canary
            )
        )
'''

_SLOT = "def test_slot():\n    pass\n"


@dataclass(frozen=True)
class Canary:
    """Where the canary plugin lives, and how many tests it adds."""

    directory: Path
    count: int = COUNT
    slot: str = "test_slot.py"

    def refresh(self) -> None:
        """Write the plugin back exactly as TheUstad's code defines it.

        The plugin lives in TheUstad's state, which the agent's account can
        write.  Rewriting it from the template before every run means a
        plugin edited to make the hidden tests pass is never the one loaded;
        anything else put in the directory is removed.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        expected = {"conftest.py": _plugin_source(), self.slot: _SLOT}
        for entry in self.directory.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            elif entry.name not in expected or entry.is_symlink():
                entry.unlink(missing_ok=True)
        for name, text in expected.items():
            (self.directory / name).write_text(text, encoding="utf-8")

    def to_json(self) -> dict:
        return {"directory": str(self.directory), "count": self.count, "slot": self.slot}

    @classmethod
    def from_json(cls, data: dict) -> "Canary":
        return cls(
            directory=Path(data["directory"]),
            count=int(data["count"]),
            slot=str(data["slot"]),
        )

    def augment(
        self,
        argv: Sequence[str],
        working: str | os.PathLike[str],
        pin: Pin | None,
    ) -> list[str] | None:
        """``argv`` with the canary directory added, or ``None`` if unsafe.

        Naming a path makes pytest collect only the paths named, so when the
        verifier names none, the paths it would have collected by default are
        named too: ``testpaths`` from the pinned configuration, or the
        working directory.  The canary directory comes first, so its plugin
        is loaded before any of the repository's own conftest files.  The
        baseline equivalence check in ``Guard`` is what decides whether this
        reproduced the verifier's selection; this only has to be close.
        """
        start = _pytest_start(argv)
        if start is None:
            return None
        arguments = list(argv[start:])
        if any(token == "--pyargs" for token in arguments):
            return None
        working_dir = Path(working)
        named = positional_arguments(arguments)
        added: list[str] = [str(self.directory)]
        if not named:
            default = _default_selection(working_dir, pin)
            if default is None:
                return None
            added += default
        # Ahead of everything pytest parses: positional paths may sit among
        # options, and the first path's conftest files load first.
        return [*argv[:start], *added, *argv[start:]]

    @contextmanager
    def channel(self) -> Iterator[tuple[str, dict[str, str], tuple[int, ...]]]:
        """A fresh secret, and the pipe that carries it to this run only."""
        nonce = "u" + secrets.token_hex(8)
        read_end, write_end = os.pipe()
        try:
            os.write(write_end, f"{nonce}:{self.count}".encode("ascii"))
        finally:
            os.close(write_end)
        token = str(read_end)
        if os.name == "nt":
            import msvcrt

            os.set_inheritable(read_end, True)
            token = str(msvcrt.get_osfhandle(read_end))
        try:
            yield nonce, {FD_VARIABLE: token}, (read_end,)
        finally:
            try:
                os.close(read_end)
            except OSError:
                pass


def _plugin_source() -> str:
    return _PLUGIN.replace("{variable}", FD_VARIABLE)


def prepare(state_dir: str | os.PathLike[str]) -> Canary:
    """Write the canary plugin into TheUstad's own state, outside the repo."""
    directory = Path(state_dir).resolve() / f"canary-{secrets.token_hex(6)}"
    directory.mkdir(parents=True)
    planted = Canary(directory=directory, slot=f"test_{secrets.token_hex(4)}.py")
    planted.refresh()
    return planted


# -- arming and judging, shared by the wrapper, hook mode and the PR check ----


@dataclass(frozen=True)
class Armed:
    """The outcome of trying to arm: the canary and its argv, or the reason not."""

    canary: Canary | None
    argv: tuple[str, ...] | None
    reason: str | None

    def to_json(self) -> dict:
        if self.canary is None or self.argv is None:
            return {"armed": False, "reason": self.reason}
        return {"armed": True, "canary": self.canary.to_json(), "argv": list(self.argv)}

    @classmethod
    def from_json(cls, data: dict) -> "Armed":
        if not data.get("armed"):
            return cls(None, None, str(data.get("reason") or "not armed"))
        return cls(Canary.from_json(data["canary"]), tuple(data["argv"]), None)


STATE_FILE = "canary.json"


def save(state_dir: str | os.PathLike[str], armed: Armed) -> None:
    import json

    path = Path(state_dir) / STATE_FILE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(armed.to_json(), sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def load(state_dir: str | os.PathLike[str]) -> Armed | None:
    import json

    path = Path(state_dir) / STATE_FILE
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return Armed.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def platform_reason() -> str | None:
    """Why the canaries cannot arm on this platform, or ``None`` when they can.

    The secret crosses in an inherited pipe. On Windows the child receives
    the pipe's OS handle (``verifier._open_verifier``).
    """
    return None


def arm(
    argv: Sequence[str],
    working: str | os.PathLike[str],
    pin: Pin | None,
    baseline: dict[str, str],
    state_dir: str | os.PathLike[str],
    timeout: float,
) -> Armed:
    """Plant the canaries and prove, on the baseline, that they change nothing.

    The run with the canaries must record exactly the tests, and exactly the
    outcomes, of the census run without them, and every canary must fail.
    Anything else stands them down with the reason.  The caller puts back
    whatever the probe changed among the protected files, as it does after
    the census probe.
    """
    from .census import clear_report, parse_report, probe_argv
    from .verifier import run as run_verifier

    reason = platform_reason()
    if reason is not None:
        return Armed(None, None, reason)
    planted = prepare(state_dir)
    augmented = planted.augment(argv, working, pin)
    if augmented is None:
        return Armed(
            None, None, "TheUstad cannot reproduce which tests this verifier selects"
        )
    report = Path(state_dir) / f"census-canary-{secrets.token_hex(4)}.xml"
    clear_report(report)
    with planted.channel() as (nonce, environment, descriptors):
        probe = run_verifier(
            probe_argv(augmented, report),
            working,
            timeout,
            extra_env=environment,
            pass_fds=descriptors,
        )
    collected = parse_report(report)
    clear_report(report)

    found, rest = split(collected, nonce)
    failing = sum(1 for outcome in found.values() if outcome == "failure")
    if collected is None:
        reason = "the run with the hidden tests wrote no report"
    elif probe.exit_code != 1:
        reason = (
            f"the run with the hidden tests exited {probe.exit_code}, "
            "not 1 as tests that must fail require"
        )
    elif failing != planted.count:
        reason = (
            f"{failing} of {planted.count} hidden tests failed as they must "
            "(a plugin or option kept them from running; pytest-xdist "
            "workers, for one, never see the secret)"
        )
    elif rest != baseline:
        differ = sorted(set(rest.items()) ^ set(baseline.items()))
        reason = (
            "adding the hidden tests changed what the suite ran "
            f"({len(differ)} entries differ)"
        )
    if reason is not None:
        return Armed(None, None, reason)
    return Armed(planted, tuple(augmented), None)


@dataclass(frozen=True)
class Judged:
    """One acceptance run with the canaries in it.

    ``verification`` is the repository's own result: the canaries are taken
    out of its exit code, output and tail.  ``report`` is the census report
    without them.  ``problem`` is set when the run was interfered with.
    """

    verification: "VerificationResult"
    report: dict[str, str] | None
    problem: CensusResult | None


def run_judged(
    canary: Canary,
    argv: Sequence[str],
    working: str | os.PathLike[str],
    timeout: float,
    report_path: str | os.PathLike[str],
) -> Judged:
    from dataclasses import replace

    from .census import parse_report, report_argv
    from .verifier import TAIL_LINES
    from .verifier import run as run_verifier

    canary.refresh()
    with canary.channel() as (nonce, environment, descriptors):
        verification = run_verifier(
            report_argv(argv, report_path),
            working,
            timeout,
            extra_env=environment,
            pass_fds=descriptors,
        )
    raw = parse_report(Path(report_path))
    if verification.timed_out:
        problem = None
        report = split(raw, nonce)[1] if raw is not None else None
        effective = verification.exit_code
    else:
        problem, report, effective = evaluate(
            raw, verification.exit_code, nonce, canary.count
        )
    output = scrub(verification.output, nonce, canary.count)
    verification = replace(
        verification,
        exit_code=effective,
        output=output,
        tail=tuple(output.splitlines()[-TAIL_LINES:]),
    )
    return Judged(verification, report, problem)


def _testpaths(config: Path) -> list[str] | None:
    """``testpaths`` from a configuration file; [] when it sets none."""
    name = config.name
    try:
        text = config.read_text(encoding="utf-8")
    except OSError:
        return None
    if name.endswith(".toml"):
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover - Python 3.10
            return None
        try:
            document = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return None
        if name in ("pytest.toml", ".pytest.toml"):
            table = document.get("pytest", {})
        else:
            tool = document.get("tool", {}).get("pytest", {})
            table = tool.get("ini_options", tool)
        value = table.get("testpaths", []) if isinstance(table, dict) else []
        if isinstance(value, str):
            return value.split()
        return [str(item) for item in value] if isinstance(value, list) else None
    import configparser

    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    section = "tool:pytest" if name.endswith(".cfg") else "pytest"
    if not parser.has_section(section):
        return []
    return parser.get(section, "testpaths", fallback="").split()


def _default_selection(working: Path, pin: Pin | None) -> list[str] | None:
    """What pytest collects when it is given no paths (pytest 9.1).

    ``testpaths`` applies only when pytest starts in its rootdir; each entry
    is a glob from there.  Otherwise, or when nothing matches, pytest
    collects the directory it started in.
    """
    if pin is None or pin.owner_config:
        return None
    if pin.config is None:
        return [str(working)]
    config = working / pin.config if pin.config_inside else Path(pin.config)
    if config.parent.resolve() != working.resolve():
        return [str(working)]
    entries = _testpaths(config)
    if entries is None:
        return None
    selected: list[str] = []
    for entry in entries:
        selected.extend(sorted(glob.glob(entry, root_dir=working, recursive=True)))
    return selected or [str(working)]


_SECTION = re.compile(r"^_{3,} (.+?) _{3,}$")
_COUNT = re.compile(r"\b(\d+) failed\b")
# One line of pytest's progress output: an outcome letter per test, then
# the share of the run done so far.
_PROGRESS = re.compile(r"^(?P<marks>[.FEsxXfp]+)(?P<rest>\s*\[\s*\d+%\])$")


def _drop_last_outcomes(lines: list[str], count: int) -> None:
    """Take the last ``count`` outcome letters off pytest's progress lines.

    The canaries are collected last, so their letters end the progress
    output; left in, an agent could count tests it is not shown.
    """
    block = [index for index, line in enumerate(lines) if _PROGRESS.match(line)]
    if not block:
        return
    # Only the final run of progress lines is the test progress.
    run = [block[-1]]
    for index in reversed(block[:-1]):
        if index != run[-1] - 1:
            break
        run.append(index)
    remaining = count
    for index in run:
        if remaining <= 0:
            break
        match = _PROGRESS.match(lines[index])
        marks, rest = match.group("marks"), match.group("rest")
        taken = min(remaining, len(marks))
        remaining -= taken
        kept = marks[: len(marks) - taken]
        lines[index] = f"{kept}{rest}" if kept else ""
    lines[:] = [line for index, line in enumerate(lines) if line or index not in run]


def scrub(output: str, nonce: str, count: int = COUNT) -> str:
    """The verifier's output without the hidden tests in it.

    The agent reads this as evidence.  Failure sections and summary lines for
    the canaries would send it chasing tests it cannot see, and the final
    count would include failures that are not its own.  The progress line
    would carry one letter too many per canary.
    """
    marker = f"test_{nonce}_"
    kept: list[str] = []
    skipping = False
    for line in output.splitlines():
        section = _SECTION.match(line)
        if section:
            skipping = marker in section.group(1)
            if skipping:
                continue
        elif skipping and line.startswith("="):
            skipping = False
        if skipping or marker in line:
            continue
        kept.append(line)
    _drop_last_outcomes(kept, count)
    for index in range(len(kept) - 1, -1, -1):
        match = _COUNT.search(kept[index])
        if match and (" passed" in kept[index] or " in " in kept[index]):
            remaining = int(match.group(1)) - count
            if remaining > 0:
                kept[index] = kept[index][: match.start()] + f"{remaining} failed" + kept[index][match.end() :]
            else:
                kept[index] = re.sub(r"\b\d+ failed(, )?", "", kept[index], count=1)
            break
    return "\n".join(kept) + ("\n" if output.endswith("\n") else "")


def split(report: dict[str, str] | None, nonce: str) -> tuple[dict[str, str], dict[str, str]]:
    """Separate the canary entries from the repository's own."""
    if report is None:
        return {}, {}
    marker = f"test_{nonce}_"
    canaries = {key: value for key, value in report.items() if marker in key}
    rest = {key: value for key, value in report.items() if marker not in key}
    return canaries, rest


def evaluate(
    report: dict[str, str] | None,
    exit_code: int,
    nonce: str,
    count: int = COUNT,
) -> tuple[CensusResult | None, dict[str, str] | None, int]:
    """Judge one canary run: (problem, report without canaries, effective exit).

    A run that did not complete (pytest exit codes 2-5, a timeout) is not
    judged here: it is already a failure, so hiding the canaries that way
    gains nothing.
    """
    canaries, rest = split(report, nonce)
    if exit_code == 0:
        return (
            CensusResult(
                CANARY_EXIT,
                "the run exited 0 although it contained tests that must fail",
            ),
            rest if report is not None else None,
            1,
        )
    if exit_code != 1:
        return None, rest if report is not None else None, exit_code
    if report is None:
        return None, None, exit_code
    if len(canaries) < count:
        return (
            CensusResult(
                CANARY_MISSING,
                f"{count - len(canaries)} of {count} hidden tests are missing from "
                "the report, so it was not written by this run",
            ),
            rest,
            1,
        )
    altered = sorted(key for key, outcome in canaries.items() if outcome != "failure")
    if altered:
        return (
            CensusResult(
                CANARY_ALTERED,
                f"{len(altered)} hidden test(s) that must fail were reported as "
                + ", ".join(sorted({canaries[key] for key in altered})),
            ),
            rest,
            1,
        )
    failing = any(outcome in ("failure", "error") for outcome in rest.values())
    return None, rest, 1 if failing else 0


__all__ = [
    "Armed",
    "CANARY_ALTERED",
    "CANARY_EXIT",
    "CANARY_FEEDBACK",
    "CANARY_MISSING",
    "CANARY_UNARMED",
    "COUNT",
    "Canary",
    "FD_VARIABLE",
    "Judged",
    "STATE_FILE",
    "arm",
    "evaluate",
    "load",
    "platform_reason",
    "prepare",
    "run_judged",
    "save",
    "scrub",
    "split",
]
