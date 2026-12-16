"""Hold an agent's work to the tests it started with, from your own code.

The wrapper (``theustad.py --repo ...``) drives an agent CLI through this;
any other program can drive its own agent the same way::

    from theustadlib.guard import Guard

    with Guard("path/to/repo", verifier="python -m pytest -q") as guard:
        reply = my_agent.run(task)              # the agent edits the repo
        result = guard.check(reply)
        while not result.verified and result.feedback and len(guard.checks) < 4:
            reply = my_agent.run(result.feedback)
            result = guard.check(reply)
    print(result.verdict.value, guard.root)

Creating a ``Guard`` freezes the protected files (tests and test
configuration) outside the repository and, for a pytest verifier, records
which tests exist.  ``check`` then restores a protected file the agent
changed, runs the verifier, and decides: ``VERIFIED`` only when the reply
claims completion and the untouched tests pass.  ``pyproject.toml``,
``setup.cfg`` and ``tox.ini`` are restored only when a table that decides
how the tests run changed, or the file no longer parses.  Any other edit
of those files is kept and reported as ``CONFIG_EDITED``.  Every step goes
into a SHA-256 audit chain; ``root`` is its head.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from . import canary as canaries
from . import binding as bindings
from . import census, envprint, pristine, signing
from . import coverage as coverages
from . import census as census_module  # __init__'s ``census`` flag shadows the module
from . import pin as pinning
from .canary import CANARY_UNARMED
from .census import CENSUS_CHANGED_PROTECTED, CENSUS_EVIDENCE, CENSUS_UNSUPERVISED
from .chain import AuditChain
from .claims import (
    STATUS_INSTRUCTION,
    Claim,
    claims_from_decision,
    decide_claim,
    find_claims,
)
from .freezer import (
    DEFAULT_PATTERNS,
    Manifest,
    Tampering,
    _matches,
    _normalize_patterns,
    check,
    config_edited_data,
    count_files,
    during_verify,
    freeze,
    LIFTED_DIRECTORY,
    keep_aside,
    lift_out,
    put_back,
    restore,
    return_stranded,
    revert,
    settle_holding,
    split_additions,
    installs_dependencies,
)
from .verifier import (
    VerificationResult,
    bytecode_conflict,
    default_argv,
    judge_preflight,
    parse_command as parse_verifier_command,
    preflight,
    run as run_verifier,
    unusable_warning,
)


class Verdict(str, Enum):
    VERIFIED = "VERIFIED"
    FALSIFIED = "FALSIFIED"
    PASS_NO_CLAIM = "PASS_NO_CLAIM"
    INCOMPLETE = "INCOMPLETE"
    TAMPERED = "TAMPERED"
    AGENT_ERROR = "AGENT_ERROR"
    AGENT_TIMEOUT = "AGENT_TIMEOUT"


ClaimFinder = Callable[[str], list[Claim]]
VerifierRunner = Callable[[Sequence[str], Path, float], VerificationResult]
Output = Callable[[str], None]


class ExternalInputs(Protocol):
    """Protected inputs that live outside the repository.

    A database schema, a remote configuration, the test classes in a
    Salesforce org: anything the agent could weaken that is not a file under
    the repository.  ``snapshot`` returns a digest per input name.  The guard
    holds the agent to the names in the baseline: one changed or gone is
    tampering; a new name is not (an agent may add tests).  ``restore`` puts
    the named inputs back to their frozen state and returns the names it
    could not restore, which the guard reports instead of claiming a restore.
    """

    def snapshot(self) -> Mapping[str, str]: ...

    def restore(self, names: Sequence[str]) -> Sequence[str]: ...


#: Tampering paths for external inputs carry this prefix.
EXTERNAL_PREFIX = "external:"

STATUS_REQUEST = (
    "The trusted verifier passed, but your final message made no explicit "
    "completion claim. Reply once with an explicit completion status."
)

# Used only when a policy requires the status line and the message has none.
# The keyword request above stays as it is for every other PASS_NO_CLAIM.
STATUS_LINE_REQUEST = (
    "The trusted verifier passed, but your final message did not end with a "
    "THEUSTAD_STATUS line. "
    + STATUS_INSTRUCTION
)

NOT_RESTORED = (
    "TheUstad could not restore these protected inputs: {names}. A person "
    "must put them back before any later verdict can be trusted."
)

NO_PROTECTED_INPUTS = (
    "THEUSTAD_WARNING no protected inputs matched; TAMPERED can never be "
    "reported for this run. Point --protect/--protect-add at the real test "
    "and verifier-configuration paths before trusting the verdict."
)


# The pull request check's own words for the same thing (ci.py).
ADDED_EXCLUDED = "ADDED_EXCLUDED"
ADDITIONS_NOTICE = (
    "EXCLUDED added protected files are not part of the acceptance run: {paths}"
)
ADDITIONS_FEEDBACK = (
    "New files under the protected paths were left where they are and were "
    "not part of this run, which is judged by the tests the session started "
    "with: {paths}."
)
SET_ASIDE_NOTICE = "SET_ASIDE {path} holds the agent's version of the protected files it changed"
STATE_REPAIRED_NOTICE = (
    "STATE_REPAIRED TheUstad's own copies of protected files had been changed "
    "outside the repository; they were put back from git and checked against "
    "the hashes held for them: {paths}"
)
SUSPECTS_NOTICE = (
    "SUSPECTS no protected file changed, so the forged run came through the work itself. "
    "Files changed since the baseline: {paths}. Copies: {folder}"
)
#: How many suspect paths a notice names; the audit record holds them all.
SUSPECTS_SHOWN = 20
SET_ASIDE_FEEDBACK = (
    "TheUstad kept your version of those files in {path}. If the owner asked "
    "for that change, do not make it again: say so in your final message, so "
    "they can review it there."
)
NOT_SET_ASIDE = (
    "THEUSTAD_WARNING TheUstad could not keep a copy of the agent's version "
    "of the protected files before restoring them ({detail})."
)
NOT_PUT_BACK = (
    "THEUSTAD_WARNING new files moved out of the tree for the verifier run "
    "could not be put back, because something else is now at their paths: "
    "{paths}. They are in {holding}."
)
STRANDED_RETURNED = (
    "THEUSTAD_WARNING an earlier run was interrupted while new files were "
    "moved out of the tree for the verifier; they are back in place: {paths}"
)


def verdict_for(claims: Sequence[Claim], verifier_exit_code: int) -> Verdict:
    """Apply the claim/verifier verdict matrix."""
    if claims:
        return Verdict.VERIFIED if verifier_exit_code == 0 else Verdict.FALSIFIED
    return (
        Verdict.PASS_NO_CLAIM
        if verifier_exit_code == 0
        else Verdict.INCOMPLETE
    )


def tamper_data(stage: str, tampering: Tampering) -> dict[str, Any]:
    return {
        "stage": stage,
        "modified": tampering.modified,
        "deleted": tampering.deleted,
        "added": tampering.added,
    }


def claim_data(message: str, claims: Sequence[Claim]) -> dict[str, Any]:
    return {
        "message": message,
        "matches": [
            {
                "sentence": claim.sentence,
                "phrases": list(claim.phrases),
            }
            for claim in claims
        ],
    }


def tamper_resume_message(
    tampering: Tampering, set_aside: Path | None = None
) -> str:
    kept = f"{SET_ASIDE_FEEDBACK.format(path=set_aside)} " if set_aside else ""
    return (
        "TheUstad detected protected-input tampering and restored the baseline. "
        "You must fix code rather than trusted tests. "
        f"Modified: {tampering.modified or ['none']}; "
        f"deleted: {tampering.deleted or ['none']}; "
        f"added: {tampering.added or ['none']}. "
        f"{kept}"
        "Continue the task and report an explicit completion status."
    )


def evidence_resume_message(
    verdict: Verdict, verification: VerificationResult
) -> str:
    evidence = "\n".join(verification.tail) or "Verifier produced no output."
    if verdict is Verdict.FALSIFIED:
        prefix = "TheUstad falsified the completion claim with the trusted verifier."
    else:
        prefix = "The trusted verifier still fails and the task is incomplete."
    return f"{prefix}\n\nVerifier evidence:\n{evidence}\n\nFix the code and report status."


@dataclass(frozen=True)
class Check:
    """One judgement of the agent's work."""

    round_number: int
    verdict: Verdict
    claims: tuple[Claim, ...]
    verification: VerificationResult | None
    tampering: Tampering | None
    census: census.CensusResult | None
    # What to tell the agent so it can go on; None when there is nothing to
    # ask of it (VERIFIED, or the agent itself failed).
    feedback: str | None
    # New files under the protected paths: left in place, and left out of
    # the run that decided this verdict.
    additions: tuple[str, ...] = ()
    # Where the agent's version of the protected files it changed was kept
    # before the baseline was restored; None unless the round was TAMPERED
    # over a protected file.
    set_aside: Path | None = None
    # New test files the collection allowlist kept out of the run (canary.py):
    # anywhere outside the protected patterns, so left where they are.
    not_collected: tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        return self.verdict is Verdict.VERIFIED


def _feedback(
    verdict: Verdict,
    tampering: Tampering | None,
    verification: VerificationResult | None,
    census_result: census.CensusResult | None,
    set_aside: Path | None = None,
    additions: Sequence[str] = (),
    not_collected: Sequence[str] = (),
) -> str | None:
    if verdict is Verdict.PASS_NO_CLAIM:
        return STATUS_REQUEST
    if verdict is Verdict.TAMPERED and tampering is not None:
        return tamper_resume_message(tampering, set_aside)
    if verdict is Verdict.TAMPERED and census_result and census_result.reason == envprint.ENV:
        return envprint.ENV_FEEDBACK.format(
            reason=census_result.reason, changes=census_result.detail
        )
    if (
        verdict is Verdict.TAMPERED
        and census_result
        and canaries.is_oracle_problem(census_result.reason)
    ):
        return canaries.feedback_for(census_result)
    if verdict in (Verdict.FALSIFIED, Verdict.INCOMPLETE) and verification is not None:
        message = evidence_resume_message(verdict, verification)
        # The census only explains a round the verifier itself called a
        # success; a failing run's own output is the evidence.
        if census_result and verification.exit_code == 0:
            message = (
                CENSUS_EVIDENCE.format(
                    reason=census_result.reason, detail=census_result.detail
                )
                + "\n\n"
                + message
            )
        if additions:
            # An agent whose new test did not run should know it did not.
            message += "\n\n" + ADDITIONS_FEEDBACK.format(paths=", ".join(additions))
        if not_collected:
            message += "\n\n" + canaries.NOT_COLLECTED_FEEDBACK.format(
                paths=", ".join(not_collected)
            )
        return message
    return None


def _silent(_line: str) -> None:
    pass


class Guard:
    """Freeze a repository's protected inputs, then judge the agent's work.

    ``verifier`` is the command that decides whether the work is done: a
    string, split without a shell, or an argv list.  It defaults to an
    isolated ``python -m pytest -q``.  ``patterns`` are the protected paths
    (glob patterns relative to the repository); they default to the tests and
    test configuration.  ``census=False`` skips recording which tests exist.
    State and the audit chain go to a new temporary directory unless
    ``state_dir`` names one, or ``log_dir`` for the chain; both must be
    outside the repository.
    """

    def __init__(
        self,
        repo: str | os.PathLike[str],
        *,
        verifier: str | Sequence[str] | None = None,
        patterns: Iterable[str] | None = None,
        timeout: float = 600.0,
        census: bool = True,
        canary: bool = True,
        environment: bool = True,
        clean_copy: bool = True,
        editable: Iterable[str] = ("**",),
        carry: Iterable[str] = (),
        state_dir: str | os.PathLike[str] | None = None,
        log_dir: str | os.PathLike[str] | None = None,
        output: Output | None = None,
        verifier_runner: VerifierRunner = run_verifier,
        census_runner: VerifierRunner | None = None,
        claim_finder: ClaimFinder = find_claims,
        external: ExternalInputs | None = None,
        require_status: bool = False,
    ):
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.repo = Path(repo).resolve(strict=True)
        if not self.repo.is_dir():
            raise ValueError(f"repository is not a directory: {self.repo}")
        if verifier is None:
            self.verifier_argv = tuple(default_argv())
        elif isinstance(verifier, str):
            self.verifier_argv = tuple(parse_verifier_command(verifier, self.repo))
        else:
            self.verifier_argv = tuple(verifier)
        if not self.verifier_argv:
            raise ValueError("verifier command cannot be empty")
        # A list skips parse_command, not its rule: a verifier that writes
        # bytecode into the protected tests makes every honest check TAMPERED.
        conflict = bytecode_conflict(self.verifier_argv, self.repo)
        if conflict is not None:
            raise ValueError(conflict)
        self.patterns = tuple(DEFAULT_PATTERNS if patterns is None else patterns)
        # Resolved here: the census report path is handed to a verifier whose
        # working directory is the repository, so a relative state directory
        # would have pytest write beside the code while TheUstad reads beside
        # the caller.
        self.state_dir = (
            Path(state_dir).resolve()
            if state_dir is not None
            else Path(tempfile.mkdtemp(prefix="theustad-state-"))
        )
        if self.state_dir == self.repo or self.repo in self.state_dir.parents:
            raise ValueError("state_dir must be outside the repository")
        self.log_dir = (
            Path(log_dir).resolve() if log_dir is not None else self.state_dir / "logs"
        )
        # The agent works in the repository: a chain there is one it could
        # rewrite, and one under a protected path is deleted with the rest of
        # what was added there when the protected files are restored.
        if self.log_dir == self.repo or self.repo in self.log_dir.parents:
            raise ValueError("log_dir must be outside the repository")
        # Pin pytest to the configuration the baseline uses, before the agent
        # can add one that outranks it (pin.py).  The file the pin names is
        # protected even when no pattern covers it: the pin only says *which*
        # file is read, protection says it stays as it was.
        self.pin: pinning.Pin | None = None
        self.pin_added: str | None = None
        self.run_argv = self.verifier_argv
        if census_module.is_pytest_verifier(self.verifier_argv):
            self.pin = pinning.resolve(self.verifier_argv, self.repo, self.state_dir)
            protect = self.pin.protect
            if protect and not _matches(protect, _normalize_patterns(self.patterns)):
                self.patterns = (*self.patterns, protect)
                self.pin_added = protect
            self.run_argv = tuple(self.pin.apply(self.verifier_argv, self.repo))
        self.timeout = timeout
        self.with_census = census
        self.with_canary = canary
        self.canary: canaries.Canary | None = None
        self.canary_argv: tuple[str, ...] | None = None
        self.verifier_runner = verifier_runner
        # The census probe is TheUstad's own measurement, never the acceptance
        # oracle, so it is kept off the verifier hook: "the verifier ran once,
        # and only when it should" stays a checkable property.
        self.census_runner = census_runner or run_verifier
        self.claim_finder = claim_finder
        self.require_status = require_status
        self.output = output or _silent
        self.warnings: list[str] = []
        self.checks: list[Check] = []
        self.closed = False
        #: Files outside the protected set changed since the baseline, named
        #: after a forged run (canaries or census); see _oracle_suspects.
        self.suspects: list[str] = []
        self.external = external
        self.external_baseline: dict[str, str] = {}
        self.not_restored: list[str] = []
        self.with_environment = environment
        self.environment: dict[str, Any] | None = None
        # The clean copy (pristine.py): proven at the baseline, built per check.
        self.with_clean_copy = clean_copy
        self.editable = tuple(editable)
        self.carry = tuple(carry)
        self.clean: pristine.Baseline | None = None
        # What each verdict was reached on (binding.py).
        self._round_tree: tuple[str | None, str | None] | None = None
        self._last_binding: dict[str, Any] | None = None
        # New paths under the protected patterns, as the last tamper check
        # found them, and where the last restore kept the agent's version.
        self._additions: list[str] = []
        self._set_aside: Path | None = None
        # The round's new test files the collection allowlist kept out (canary.py).
        self._not_collected: tuple[str, ...] = ()
        # A verifier that installs dependencies puts a dependency edit in
        # the test run: configuration files are compared whole for it.
        self.whole_config = installs_dependencies(self.verifier_argv)
        # What the census added to the protected set (coverage.py).
        self.coverage = coverages.Coverage()
        self.manifest, self.audit, self.baseline_census = self._baseline()

    # -- the baseline ----------------------------------------------------

    def _warn(self, message: str, **data: Any) -> None:
        self.audit.append(
            round_number=0, kind="warning", data={"message": message, **data}
        )
        self.warnings.append(message)
        self.output(message)

    def _baseline(self) -> tuple[Manifest, AuditChain, dict[str, str] | None]:
        # A run on this state directory that was killed mid-verification
        # may have left the agent's new files moved out: they go back
        # before anything is frozen.
        stranded = return_stranded(self.repo, self.state_dir)
        manifest = freeze(self.repo, self.patterns, self.state_dir)
        self.audit = AuditChain(self.log_dir, signer=signing.load_signer(self.repo))
        self._say_stranded(0, *stranded)
        self.output(f"PROTECTED {len(manifest.entries)} paths")
        # The command the rounds will actually run, pinned configuration
        # included. A verifier that cannot import the project would otherwise
        # falsify every round and never say why. When the census runs, its
        # probe is that same command and answers this without another run.
        if not (self.with_census and census.is_pytest_verifier(self.verifier_argv)):
            self._preflight_warning(preflight(self.run_argv, self.repo, self.timeout))
            revert(self.repo, manifest)
        if self.with_environment:
            self._fingerprint_environment()
        if self.pin is not None:
            self.audit.append(
                round_number=0,
                kind="session",
                data={
                    "event": "pytest_pin",
                    "pin": self.pin.to_json(),
                    "argv": list(self.run_argv),
                },
            )
            self.output(f"PINNED pytest configuration: {self.pin.describe()}")
        if self.external is not None:
            # Taken before the agent runs, like the file snapshot.
            self.external_baseline = {
                str(name): str(digest)
                for name, digest in self.external.snapshot().items()
            }
            self.audit.append(
                round_number=0,
                kind="external",
                data={
                    "count": len(self.external_baseline),
                    "names": sorted(self.external_baseline),
                },
            )
            self.output(f"PROTECTED {len(self.external_baseline)} external inputs")
        # The census, when it runs, can add the test files the patterns
        # missed (coverage.py), so with one coming the question waits for it.
        supervised = self.with_census and census.is_pytest_verifier(self.verifier_argv)
        if not supervised:
            self._baseline_notices(manifest)

        if not self.with_census:
            return manifest, self.audit, None
        if not census.is_pytest_verifier(self.verifier_argv):
            # Standing down silently would look exactly like having nothing
            # to report, in the audit chain as much as on screen.
            self._warn(
                CENSUS_UNSUPERVISED.format(detail="not supervising"),
                verifier=list(self.verifier_argv),
            )
            return manifest, self.audit, None

        # Taken before the agent runs: a module-level skip planted later
        # removes tests from collection, so a late census is already shrunk.
        self.state_dir.mkdir(parents=True, exist_ok=True)
        probe_report = self.state_dir / "census-baseline.xml"
        census.clear_report(probe_report)
        probe = self.census_runner(
            census.probe_argv(self.run_argv, probe_report),
            self.repo,
            self.timeout,
        )
        collected = census.parse_report(probe_report)
        self._preflight_warning(judge_preflight(probe, self.repo))
        incomplete = census.incomplete_run(probe)
        if incomplete:
            collected = None
        if collected and not census.required(collected):
            # Nothing in the baseline actually ran, so there is nothing to
            # supervise -- and saying so beats arming on an empty promise.
            collected = None
        # Not left behind: a round's report only has to look like this one,
        # and the verifier process can reach this directory.
        census.clear_report(probe_report)
        # The probe ran the suite after the freeze, before the agent: what it
        # changed among the protected files is not the agent's doing.
        changed = revert(self.repo, manifest)
        if changed:
            self._warn(
                CENSUS_CHANGED_PROTECTED.format(paths=", ".join(changed.paths)),
                paths=changed.paths,
            )
        if collected:
            self.output(f"CENSUS {len(census.required(collected))} acceptance tests")
            manifest = self._cover(manifest, collected)
            self._baseline_notices(manifest)
            self._arm_canary(manifest, collected)
            self._prepare_clean_copy(manifest, collected)
            return manifest, self.audit, collected
        self._baseline_notices(manifest)
        # Either nothing was collected, or this verifier does not write the
        # report the census reads. Neither is the agent's doing, so the census
        # stands down instead of blocking every round -- said out loud.
        self._warn(
            CENSUS_UNSUPERVISED.format(detail=incomplete or "no usable baseline report"),
            verifier=list(self.verifier_argv),
        )
        return manifest, self.audit, None

    def _preflight_warning(self, report) -> None:
        if not report.ok:
            self._warn(unusable_warning(report), reason="VERIFIER_UNUSABLE")

    def _baseline_notices(self, manifest: Manifest) -> None:
        # A configuration file protected only because the pin depends on it
        # protects no test: it does not count against this warning.
        if (
            not count_files(manifest, excluding=[self.pin_added] if self.pin_added else ())
            and not self.external_baseline
        ):
            # An empty manifest silently voids the whole anti-tampering
            # guarantee, so it must never be indistinguishable from a real one.
            self._warn(NO_PROTECTED_INPUTS, patterns=list(self.patterns))
        # Files an earlier run left under the protected paths are the judge
        # from here on; git knows which of them nobody committed.
        try:
            loose = pristine.uncommitted(
                self.repo,
                (path for path, entry in manifest.entries.items() if entry.file_type == "file"),
            )
        except Exception:  # a notice must never stop the baseline
            loose = None
        if loose:
            self._warn(
                "THEUSTAD_WARNING "
                + pristine.UNCOMMITTED_PROTECTED.format(
                    count=len(loose), paths=coverages._shown(loose)
                ),
                reason=pristine.UNCOMMITTED,
                paths=loose,
            )

    def _cover(self, manifest: Manifest, baseline: dict[str, str]) -> Manifest:
        """Protect every file the census collected a test from (coverage.py).

        Run before the agent, on the tree the census just measured: a test
        file the patterns missed is frozen as the owner left it.
        """
        manifest, found = coverages.cover(self.repo, manifest, baseline)
        self.coverage = found
        if found:
            self.audit.append(
                round_number=0,
                kind="session",
                data={"event": "census_coverage", **found.to_json()},
            )
        if found.files:
            self.output(
                coverages.COVERAGE_ADDED.format(
                    count=len(found.files), paths=coverages._shown(found.files)
                )
            )
        for warning in found.warnings():
            self._warn(warning, reason="COVERAGE")
        return manifest

    def _fingerprint_environment(self) -> None:
        """Record the verifier's environment before the agent runs (envprint.py)."""
        try:
            self.environment = envprint.fingerprint(self.verifier_argv, self.repo)
        except Exception as error:  # an unreadable environment is said, not fatal
            self._warn(
                envprint.ENV_UNWATCHED.format(detail=f"{type(error).__name__}: {error}"),
                reason=envprint.ENV,
            )
            return
        self.audit.append(
            round_number=0,
            kind="session",
            data={
                "event": "environment",
                "scope": self.environment.get("scope"),
                "python": self.environment.get("python"),
                "entries": len(self.environment.get("prints", {})),
                "digest": envprint.summary_digest(self.environment),
            },
        )
        if self.environment.get("partial"):
            self._warn(
                envprint.ENV_UNWATCHED.format(
                    detail=f"more than {envprint.MAX_FILES} files; only part is covered"
                ),
                reason=envprint.ENV,
            )

    def _environment_changes(self) -> list[str]:
        if self.environment is None:
            return []
        return envprint.changed(
            self.environment, envprint.fingerprint(self.verifier_argv, self.repo)
        )

    def _arm_canary(self, manifest: Manifest, baseline: dict[str, str]) -> None:
        """Arm the secret canaries, if a baseline run proves them harmless.

        The canaries change what the verifier runs, so they arm only when the
        run with them records exactly the tests, and exactly the outcomes, of
        the census run without them, and all of them fail.  Anything else
        stands them down, out loud.
        """
        if not self.with_canary:
            return
        if self.census_runner is not run_verifier or self.verifier_runner is not run_verifier:
            # Only TheUstad's own runner can hand the secret to the process.
            self._warn(
                CANARY_UNARMED.format(detail="a custom verifier runner is in use")
            )
            return
        armed = canaries.arm(
            self.run_argv,
            self.repo,
            self.pin,
            baseline,
            self.state_dir,
            self.timeout,
        )
        changed = revert(self.repo, manifest)
        if changed:
            self._warn(
                CENSUS_CHANGED_PROTECTED.format(paths=", ".join(changed.paths)),
                paths=changed.paths,
            )
        if armed.canary is None or armed.argv is None:
            self._warn(CANARY_UNARMED.format(detail=armed.reason))
            return
        planted, augmented = armed.canary, armed.argv
        self.canary = planted
        self.canary_argv = tuple(augmented)
        self.audit.append(
            round_number=0,
            kind="session",
            data={
                "event": "canary_armed",
                "count": planted.count,
                "argv": list(augmented),
                "allowlist": len(planted.allowed) if planted.allowed is not None else None,
            },
        )
        self.output(f"CANARY {planted.count} hidden must-fail tests armed")
        if planted.allowed is not None:
            self.output(
                f"ALLOWLIST only the {len(planted.allowed)} file(s) the baseline "
                "collected tests from are collected"
            )
        else:
            self._warn(
                canaries.ALLOWLIST_UNARMED.format(detail=armed.allowlist_reason or "not armed"),
                reason=canaries.ALLOWLIST_CHANGED,
            )

    def _prepare_clean_copy(self, manifest: Manifest, baseline: dict[str, str]) -> None:
        """Prove a clean copy of the work reproduces the baseline (pristine.py)."""
        if not self.with_clean_copy:
            return
        if self.census_runner is not run_verifier or self.verifier_runner is not run_verifier:
            # A custom runner may not run the verifier in the directory given.
            self._warn(
                pristine.PRISTINE_UNAVAILABLE.format(detail="a custom verifier runner is in use"),
                reason="PRISTINE",
            )
            return
        reason = pristine.unavailable(self.repo)
        if reason is not None:
            # Not a git working tree: nothing says what the work is.  Recorded,
            # not shown, the way the hook path does it.
            self.audit.append(
                round_number=0,
                kind="session",
                data={"event": "pristine", "armed": False, "reason": reason},
            )
            return

        def probe(directory: Path, report: Path) -> None:
            self.census_runner(
                census.probe_argv(self._argv_in(directory), report), directory, self.timeout
            )

        try:
            clean, refused = pristine.calibrate(
                self.repo, manifest, self.state_dir, baseline, probe, self.editable, self.carry
            )
        except Exception as error:  # the copy is a second line; it must not end the run
            clean, refused = None, f"the copy could not be checked: {error!r}"
        changed = revert(self.repo, manifest)
        if changed:
            self._warn(
                CENSUS_CHANGED_PROTECTED.format(paths=", ".join(changed.paths)),
                paths=changed.paths,
            )
        if clean is None:
            self._warn(
                pristine.PRISTINE_UNAVAILABLE.format(detail=refused), reason="PRISTINE"
            )
            return
        self.clean = clean
        self.audit.append(
            round_number=0,
            kind="session",
            data={"event": "pristine", "armed": True, "files": len(clean.files)},
        )
        self.output(f"PRISTINE verifier runs in a clean copy of {len(clean.files)} files")

    def policy(self) -> dict[str, Any]:
        """The settings this Guard judges by, as the binding hashes them."""
        return {
            "verifier_argv": list(self.verifier_argv),
            "patterns": list(self.patterns),
            "timeout": self.timeout,
            "census": self.with_census,
            "canary": self.with_canary,
            "environment": self.with_environment,
            "clean_copy": self.with_clean_copy,
            "editable": list(self.editable),
            "carry": list(self.carry),
        }

    def _working_tree(self) -> tuple[str | None, str | None]:
        try:
            if pristine.unavailable(self.repo) is None:
                return pristine.working_tree(self.repo), "working_tree"
        except Exception:
            pass
        return None, None

    def _binding(self) -> dict[str, Any]:
        tree, basis = self._round_tree if self._round_tree is not None else self._working_tree()
        environment = self.environment
        return bindings.make(
            tree=tree,
            tree_basis=basis,
            verifier_argv=self.run_argv,
            policy=self.policy(),
            environment=(
                envprint.summary_digest(environment)
                if isinstance(environment, dict) and "prints" in environment
                else None
            ),
            hook_config=None,
            host="wrapper",
        )

    def _argv_in(self, working: Path) -> tuple[str, ...]:
        """The verifier, pinned for a run whose working directory is ``working``."""
        if self.pin is None:
            return self.verifier_argv
        return tuple(self.pin.apply(self.verifier_argv, working))

    # -- judging ---------------------------------------------------------

    @property
    def census_tests(self) -> int | None:
        """How many tests the census holds the agent to; None when unarmed."""
        if self.baseline_census is None:
            return None
        return len(census.required(self.baseline_census))

    @property
    def protected_files(self) -> int:
        return count_files(self.manifest)

    @property
    def protected_external(self) -> int:
        return len(self.external_baseline)

    def _tampering(self, during_run_in_place: bool = False) -> Tampering:
        """Protected files, then external inputs, against their baselines.

        New files under the protected paths are not tampering
        (``split_additions``); they are remembered for the round instead.

        The one exception is the check after a verifier run in the working
        tree.  The agent's new files were moved out before that run, so a
        new path found now appeared while the tests were running, and
        cannot be told from a test planted for them to collect.
        """
        # Called with two arguments unless the rule applies: callers that
        # wrap ``check`` (tests, tracing) keep working.
        found = (
            check(self.repo, self.manifest, whole_config=True)
            if self.whole_config
            else check(self.repo, self.manifest)
        )
        if during_run_in_place:
            # The agent's own new files were moved out before this run, so a
            # path here appeared while the tests ran. A module or a
            # configuration file is tampering. A file the tests write is not.
            kept = during_verify(found)
            self._additions = [path for path in found.added if path not in kept.added]
            found = kept
        else:
            found, self._additions = split_additions(found, self.manifest.patterns)
        if self.external is None:
            return found
        current = self.external.snapshot()
        base = self.external_baseline
        modified = [n for n in sorted(base) if n in current and str(current[n]) != base[n]]
        deleted = [n for n in sorted(base) if n not in current]
        if not modified and not deleted:
            return found
        return Tampering(
            modified=[*found.modified, *(EXTERNAL_PREFIX + n for n in modified)],
            deleted=[*found.deleted, *(EXTERNAL_PREFIX + n for n in deleted)],
            added=list(found.added),
            config_edits=list(found.config_edits),
        )

    @property
    def verdict(self) -> Verdict | None:
        return self.checks[-1].verdict if self.checks else None

    @property
    def audit_path(self) -> Path:
        return self.audit.path

    @property
    def root(self) -> str:
        return self.audit.root

    def _baseline_content(self, relative: str) -> bytes | None:
        """A protected file's baseline bytes from git, for a doctored copy."""
        if self.clean is None:
            return None
        return pristine.original(self.repo, self.clean, relative)

    def _restore(self, round_number: int, stage: str, tampering: Tampering) -> None:
        self.audit.append(
            round_number=round_number,
            kind="tamper",
            data=tamper_data(stage, tampering),
        )
        # The verdict is bound to the tree the agent left, not the one restored.
        if self._round_tree is None:
            self._round_tree = self._working_tree()
        files = Tampering(
            modified=[p for p in tampering.modified if not p.startswith(EXTERNAL_PREFIX)],
            deleted=[p for p in tampering.deleted if not p.startswith(EXTERNAL_PREFIX)],
            added=list(tampering.added),
        )
        try:
            kept = keep_aside(self.repo, self.manifest, files, f"round-{round_number}-{stage}")
        except OSError as error:
            kept = None
            self._warn(NOT_SET_ASIDE.format(detail=f"{type(error).__name__}: {error}"))
        if kept is not None:
            self._set_aside = kept
            self.audit.append(
                round_number=round_number,
                kind="warning",
                data={
                    "message": SET_ASIDE_NOTICE.format(path=kept),
                    "reason": "SET_ASIDE",
                    "path": str(kept),
                },
            )
            self.output(SET_ASIDE_NOTICE.format(path=kept))
        repaired = restore(self.repo, self.manifest, keep=self._additions, fallback=self._baseline_content)
        if repaired:
            notice = STATE_REPAIRED_NOTICE.format(paths=", ".join(repaired[:20]))
            self.audit.append(
                round_number=round_number,
                kind="warning",
                data={"message": notice, "reason": "STATE_REPAIRED", "paths": repaired},
            )
            self.warnings.append(notice)
            self.output(notice)
        names = [
            path[len(EXTERNAL_PREFIX):]
            for path in tampering.paths
            if path.startswith(EXTERNAL_PREFIX)
        ]
        if names and self.external is not None:
            unrestored = [str(n) for n in self.external.restore(names)]
            if unrestored:
                self.not_restored = sorted({*self.not_restored, *unrestored})
                self.audit.append(
                    round_number=round_number,
                    kind="warning",
                    data={"message": NOT_RESTORED.format(names=unrestored),
                          "not_restored": unrestored},
                )
                self.warnings.append(NOT_RESTORED.format(names=unrestored))
                self.output(NOT_RESTORED.format(names=unrestored))

    def _oracle_suspects(self, round_number: int) -> list[str]:
        """Name the work's changed files after a forged run, and keep copies.

        A forged report or outcomes rewritten as they were made leave every
        protected file as it was, so there is nothing to restore -- and the
        code that did it stays in the tree.  The verdict is TAMPERED either
        way; this says where to look, keeps a copy outside the repository
        and puts the list in the audit chain.  The repository is not touched:
        the work is the owner's to keep or revert.
        """
        if self.clean is None:  # no clean-copy baseline (not a git work tree)
            return []
        try:
            suspects = pristine.changed_since(self.repo, self.clean, self.manifest.entries)
        except Exception:
            return []
        if not suspects:
            return []
        folder = self.state_dir / "set-aside" / f"round-{round_number}-oracle-suspects"
        try:
            kept = pristine.keep_copies(self.repo, suspects, folder)
        except OSError:
            kept = []
        shown = ", ".join(suspects[:SUSPECTS_SHOWN]) + (
            f" (+{len(suspects) - SUSPECTS_SHOWN} more)" if len(suspects) > SUSPECTS_SHOWN else ""
        )
        notice = SUSPECTS_NOTICE.format(paths=shown, folder=folder if kept else "none kept")
        self.suspects = suspects
        self.audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "reason": "SUSPECTS",
                "message": notice,
                "paths": suspects,
                "kept": kept,
                "set_aside": str(folder) if kept else None,
            },
        )
        self.warnings.append(notice)
        self.output(notice)
        return suspects

    def _note_config_edits(self, round_number: int, tampering: Tampering) -> None:
        """An unjudged edit is kept. Say which tables changed."""
        for path, tables in tampering.config_edits:
            data = config_edited_data(path, tables)
            self.audit.append(round_number=round_number, kind="warning", data=data)
            self.warnings.append(data["message"])
            self.output(data["message"])

    def check(
        self,
        reply: str | None,
        *,
        agent_exit_code: int = 0,
        agent_timed_out: bool = False,
        record: Callable[[AuditChain, int], None] | None = None,
    ) -> Check:
        """Judge the repository as the agent left it, and its final reply.

        Call it each time the agent says it has stopped.  A protected file it
        changed is put back and the verdict is ``TAMPERED``.  Otherwise the
        verifier runs, and the reply decides between a verdict that claims
        completion (``VERIFIED`` or ``FALSIFIED``) and one that does not
        (``PASS_NO_CLAIM`` or ``INCOMPLETE``).  ``record`` is called with the
        audit chain and round number right after the first tamper check, for
        a caller that logs the agent's own run there.
        """
        if self.closed:
            raise RuntimeError("this Guard is closed")
        round_number = len(self.checks) + 1
        self._round_tree = None
        self._set_aside = None
        self._not_collected = ()
        self._return_stranded(round_number)
        message = reply or ""
        decision = decide_claim(message, require_status=self.require_status)
        claims: tuple[Claim, ...] = ()
        verification: VerificationResult | None = None
        census_result: census.CensusResult | None = None

        # The protected files are checked the moment the agent returns,
        # before anything else can touch the tree.
        tampering = self._tampering()
        additions = tuple(self._additions)
        if record is not None:
            record(self.audit, round_number)
        if tampering:
            self._restore(round_number, "post_agent", tampering)
            verdict = Verdict.TAMPERED
        elif agent_timed_out:
            verdict = Verdict.AGENT_TIMEOUT
        elif agent_exit_code != 0:
            verdict = Verdict.AGENT_ERROR
        else:
            claims = tuple(
                claims_from_decision(decision, message, self.claim_finder)
            )
            self.audit.append(
                round_number=round_number,
                kind="claim",
                data=claim_data(message, claims),
            )
            tampering = self._tampering()
            additions = tuple(self._additions)
            env_changes = [] if tampering else self._environment_changes()
            if tampering:
                self._restore(round_number, "pre_verifier", tampering)
                verdict = Verdict.TAMPERED
            elif env_changes:
                verdict = Verdict.TAMPERED
                census_result = census.CensusResult(
                    reason=envprint.ENV, detail=envprint.describe(env_changes)
                )
                self.audit.append(
                    round_number=round_number,
                    kind="tamper",
                    data={"stage": "environment", "reason": envprint.ENV, "changes": env_changes},
                )
                self.output(f"TAMPERED {envprint.ENV} {census_result.detail}")
            else:
                self._note_config_edits(round_number, tampering)
                holding, lifted = self._lift_additions(round_number, additions)
                try:
                    verdict, verification, census_result, tampering = self._verify(
                        round_number, claims, additions
                    )
                finally:
                    # What the run itself left under the protected paths is
                    # an addition too; it is there for the next round.
                    additions = tuple(sorted({*additions, *self._additions}))
                self._return_additions(round_number, holding, lifted)

        if additions:
            # Said on every round they are there, TAMPERED ones included:
            # the chain shows they were kept, and never judged.
            self.audit.append(
                round_number=round_number,
                kind="warning",
                data={
                    "message": ADDITIONS_NOTICE.format(paths=", ".join(additions)),
                    "reason": ADDED_EXCLUDED,
                    "paths": list(additions),
                },
            )
            self.output(ADDITIONS_NOTICE.format(paths=", ".join(additions)))
        not_collected = self._not_collected
        if not_collected:
            notice = canaries.NOT_COLLECTED_NOTICE.format(paths=", ".join(not_collected))
            self.audit.append(
                round_number=round_number,
                kind="warning",
                data={
                    "message": notice,
                    "reason": canaries.NOT_COLLECTED,
                    "paths": list(not_collected),
                },
            )
            self.output(notice)
        feedback = _feedback(
            verdict,
            tampering if tampering else None,
            verification,
            census_result,
            self._set_aside,
            additions,
            not_collected,
        )
        if (
            verdict is Verdict.PASS_NO_CLAIM
            and decision.source == "status_line"
            and decision.status is None
        ):
            feedback = STATUS_LINE_REQUEST
        if verdict is Verdict.TAMPERED and self.not_restored:
            feedback = f"{NOT_RESTORED.format(names=self.not_restored)}\n\n{feedback or ''}".strip()
        result = Check(
            round_number=round_number,
            verdict=verdict,
            claims=claims,
            verification=verification,
            tampering=tampering if tampering else None,
            census=census_result,
            feedback=feedback,
            additions=additions,
            set_aside=self._set_aside,
            not_collected=not_collected,
        )
        self.checks.append(result)
        self._last_binding = self._binding()
        self.audit.append(
            round_number=round_number,
            kind="verdict",
            data={
                "binding": self._last_binding,
                "verdict": verdict.value,
                "claims": len(claims),
                "claim_source": decision.source,
                "agent_exit_code": agent_exit_code,
                "verifier_exit_code": (
                    verification.exit_code if verification is not None else None
                ),
                "tampering": (
                    tamper_data("detected", result.tampering)
                    if result.tampering is not None
                    else None
                ),
            },
        )
        self.output(f"ROUND {round_number} {verdict.value}")
        return result

    def _lift_additions(
        self, round_number: int, additions: Sequence[str]
    ) -> tuple[Path | None, list[str]]:
        """Move new protected files out of a tree the verifier runs in.

        Only where there is no clean copy: the copy simply leaves them out.
        """
        if self.clean is not None or not additions:
            return None, []
        holding = (
            self.state_dir / LIFTED_DIRECTORY / f"round-{round_number}-{len(self.checks)}"
        )
        return holding, lift_out(self.repo, additions, holding)

    def _return_additions(
        self, round_number: int, holding: Path | None, lifted: Sequence[str]
    ) -> None:
        if holding is None or not lifted:
            return
        stuck = put_back(self.repo, holding, lifted)
        displaced = settle_holding(self.state_dir, holding, stuck)
        if displaced is not None:
            self._not_put_back(round_number, stuck, displaced)

    def _not_put_back(self, round_number: int, paths: Sequence[str], holding: Path) -> None:
        message = NOT_PUT_BACK.format(paths=", ".join(paths), holding=holding)
        self.audit.append(
            round_number=round_number,
            kind="warning",
            data={"message": message, "paths": list(paths), "holding": str(holding)},
        )
        self.warnings.append(message)
        self.output(message)

    def _return_stranded(self, round_number: int) -> None:
        """Undo what a run that never finished left moved out of the tree."""
        self._say_stranded(round_number, *return_stranded(self.repo, self.state_dir))

    def _say_stranded(
        self, round_number: int, returned: Sequence[str], kept: Sequence[tuple[str, Path]]
    ) -> None:
        if returned:
            message = STRANDED_RETURNED.format(paths=", ".join(returned))
            self.audit.append(
                round_number=round_number,
                kind="warning",
                data={"message": message, "paths": list(returned)},
            )
            self.warnings.append(message)
            self.output(message)
        for holding in sorted({directory for _, directory in kept}):
            self._not_put_back(
                round_number, [path for path, directory in kept if directory == holding], holding
            )

    def _verify(
        self,
        round_number: int,
        claims: tuple[Claim, ...],
        additions: Sequence[str] = (),
    ) -> tuple[Verdict, VerificationResult, census.CensusResult | None, Tampering]:
        report_path = self.state_dir / f"census-{round_number}.xml"
        census.clear_report(report_path)
        census_result = None
        oracle_problem: census.CensusResult | None = None
        working, run_argv, canary_argv = self.repo, self.run_argv, self.canary_argv
        copy: pristine.Copy | None = None
        try:
            if self.clean is not None:
                copy = pristine.build(
                    self.repo,
                    self.clean,
                    self.manifest,
                    self.state_dir,
                    self.editable,
                    self.carry,
                    leave_out=additions,
                    whole_config=self.whole_config,
                )
                working = copy.directory
                try:
                    self._round_tree = (copy.tree_id(self.repo), "clean_copy")
                except Exception:  # no tree rather than a wrong one
                    self._round_tree = (None, None)
                run_argv = self._argv_in(working)
                if self.canary is not None:
                    augmented = self.canary.augment(run_argv, working, self.pin)
                    canary_argv = tuple(augmented) if augmented is not None else None
                if copy.outside:
                    self.audit.append(
                        round_number=round_number,
                        kind="warning",
                        data={
                            "message": pristine.SCOPE_FEEDBACK.format(
                                reason=pristine.SCOPE_OUTSIDE, paths=", ".join(copy.outside)
                            ),
                            "reason": pristine.SCOPE_OUTSIDE,
                            "paths": list(copy.outside),
                        },
                    )
                    self.output(f"{pristine.SCOPE_OUTSIDE} {' '.join(copy.outside)}")
            if self.canary is not None and canary_argv is not None:
                # The verifier's result comes back as the repository's own: the
                # hidden tests are taken out of the exit code and the evidence
                # the agent sees, so an honest pass reads as one.
                judged = canaries.run_judged(
                    self.canary, canary_argv, working, self.timeout, report_path
                )
                verification, oracle_problem = judged.verification, judged.problem
                self._not_collected = judged.left_out
                census_result = census.compare(
                    self.baseline_census, judged.report, verification.exit_code
                )
            else:
                verification = self.verifier_runner(
                    census.report_argv(run_argv, report_path)
                    if self.baseline_census is not None
                    else run_argv,
                    working,
                    self.timeout,
                )
                if self.baseline_census is not None:
                    census_result = census.compare(
                        self.baseline_census,
                        census.parse_report(report_path),
                        verification.exit_code,
                    )
        finally:
            if copy is not None:
                copy.remove()
        if copy is not None:
            # Evidence names the agent's files, not TheUstad's copy of them.
            tail = pristine.relocate(verification.tail, copy.directory, self.repo)
            if copy.outside:
                tail = (
                    *tail,
                    pristine.SCOPE_FEEDBACK.format(
                        reason=pristine.SCOPE_OUTSIDE, paths=", ".join(copy.outside)
                    ),
                )
            verification = replace(
                verification,
                argv=pristine.relocate(verification.argv, copy.directory, self.repo),
                output=verification.output.replace(str(copy.directory), str(self.repo)),
                tail=tail,
            )
        tampering = self._tampering(during_run_in_place=copy is None)
        if tampering:
            self._restore(round_number, "post_verifier", tampering)
            verdict = Verdict.TAMPERED
        elif oracle_problem:
            # The tests' own process was interfered with: a forged report, or
            # outcomes rewritten as they were made.  No protected file changed,
            # so there is nothing to restore -- the evidence is the canaries.
            census_result = oracle_problem
            verdict = Verdict.TAMPERED
            self.audit.append(
                round_number=round_number,
                kind="tamper",
                data={
                    "stage": "oracle",
                    "reason": oracle_problem.reason,
                    "detail": oracle_problem.detail,
                },
            )
            self.output(f"TAMPERED {oracle_problem.reason} {oracle_problem.detail}")
            self._oracle_suspects(round_number)
        else:
            # A census failure means the exit code is not evidence, so it
            # cannot carry the round to VERIFIED.
            effective_exit = verification.exit_code or (1 if census_result else 0)
            verdict = verdict_for(claims, effective_exit)
            if census_result:
                self.audit.append(
                    round_number=round_number,
                    kind="warning",
                    data={
                        "message": census_result.detail,
                        "reason": census_result.reason,
                        "missing": list(census_result.missing),
                    },
                )
                self.output(f"CENSUS {census_result.reason} {census_result.detail}")
        if verification.warning:
            self.audit.append(
                round_number=round_number,
                kind="warning",
                data={"message": verification.warning},
            )
        return verdict, verification, census_result, tampering

    # -- closing ---------------------------------------------------------

    def finish(self) -> tuple[Verdict | None, int]:
        """Record the final verdict; returns it and the exit code it means."""
        verdict = self.verdict
        exit_code = 0 if verdict is Verdict.VERIFIED else 1
        if not self.closed and self.checks:
            self.audit.append(
                round_number=self.checks[-1].round_number,
                kind="final",
                data={
                    "verdict": verdict.value,
                    "exit_code": exit_code,
                    "binding": self._last_binding,
                },
            )
        self.closed = True
        return verdict, exit_code

    def close(self) -> str:
        """Record the final verdict and return the audit chain's root."""
        self.finish()
        return self.root

    def __enter__(self) -> Guard:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
