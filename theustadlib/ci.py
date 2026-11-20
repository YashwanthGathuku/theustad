"""Check a finished change against the acceptance tests it started from.

The wrapper and hook mode supervise an agent while it works. CI mode needs no
agent integration at all: whatever produced the change -- Codex, Claude Code,
opencode, a script, a person -- it arrives as commits, and the question is the
one a careful reviewer asks. Do the acceptance tests the change started from
still pass, unedited, on the new code?

The answer is computed from three things the change cannot edit:

* the protected inputs, read from git objects of the commit the change started
  from (the merge base), never from the checkout under review;
* the policy, read from ``.theustad.json`` at that same commit; and
* a test census taken by running those tests on that commit's own tree.

The change's code is then run against the restored tests, in place, so the
dependencies the CI job installed are the ones the tests import.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Sequence

from . import binding as bindings
from . import census, signing
from . import coverage as coverages
from . import pristine as clean_copy
from .chain import AuditChain
from .freezer import (
    DEFAULT_PATTERNS,
    Manifest,
    Tampering,
    check,
    config_edited_data,
    during_verify,
    freeze,
    installs_dependencies,
    freeze_commit,
    judged_edit,
    keep_aside,
    _held,
    _in_environment,
    _matches,
    _normalize_patterns,
    _read_blobs,
    _tree_entries,
    _tree_environments,
    git_output,
    restore,
)
from . import canary as canaries
from . import pin as pinning
from .verifier import (
    VerificationResult,
    default_argv,
    parse_command,
    Preflight,
    judge_preflight,
    preflight,
    unusable_warning,
)
from .verifier import run as run_verifier


CONFIG_NAME = ".theustad.json"
# A change that edits the workflow running this check, or the policy file it
# reads, is editing its own judge.
WORKFLOW_PATTERN = ".github/workflows/**"
CI_PATTERNS = (*DEFAULT_PATTERNS, WORKFLOW_PATTERN, CONFIG_NAME)
# Protected so the change cannot point the check somewhere else, but neither
# holds an acceptance test: a policy that matches nothing besides these
# protects no test at all.
_CHECK_INPUTS = _normalize_patterns((CONFIG_NAME, WORKFLOW_PATTERN))
DEFAULT_TIMEOUT = 1800.0
_CONFIG_TYPES: dict[str, tuple[type, ...]] = {
    "verifier": (str,),
    "protect": (list,),
    "protect_add": (list,),
    "census": (bool,),
    "timeout": (int, float),
}
_LIST_CAP = 50

VerifierRunner = Callable[[Sequence[str], Path, float], VerificationResult]
Output = Callable[[str], None]


class CIVerdict(str, Enum):
    VERIFIED = "VERIFIED"
    FALSIFIED = "FALSIFIED"
    TAMPERED = "TAMPERED"
    VERIFIER_TIMEOUT = "VERIFIER_TIMEOUT"


@dataclass(frozen=True)
class CIPolicy:
    verifier_argv: tuple[str, ...]
    patterns: tuple[str, ...]
    census: bool
    timeout: float
    source: str


@dataclass(frozen=True)
class ProtectedChanges:
    """What the change itself did to protected inputs, according to git."""

    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    added: tuple[str, ...]
    # Modified files whose judged tables did not change. Not tampering.
    config_edits: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def tampered(self) -> bool:
        # Adding a test is what an honest change usually does. Only editing or
        # removing one the change started from rewrites the acceptance oracle.
        return bool(self.modified or self.deleted)


@dataclass
class CIResult:
    verdict: CIVerdict
    exit_code: int
    base: str
    head: str
    pristine: str
    policy: CIPolicy
    protected_files: int
    changes: ProtectedChanges
    restored: Tampering
    census_armed: bool
    census_tests: int
    census_detail: str
    census_result: census.CensusResult | None
    verification: VerificationResult | None
    verifier_time_tampering: Tampering | None
    warnings: list[str] = field(default_factory=list)
    audit_log: Path | None = None
    audit_root: str | None = None
    #: Interference with the test run itself, caught by the canaries.
    oracle_problem: census.CensusResult | None = None
    canary_armed: bool = False
    #: What the verdict was reached on (binding.py).
    binding: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        verification = self.verification
        census_result = self.census_result
        return {
            "verdict": self.verdict.value,
            "exit_code": self.exit_code,
            "base": self.base,
            "head": self.head,
            "pristine": self.pristine,
            "policy": {
                "verifier": list(self.policy.verifier_argv),
                "patterns": list(self.policy.patterns),
                "census": self.policy.census,
                "timeout": self.policy.timeout,
                "source": self.policy.source,
            },
            "protected_files": self.protected_files,
            "changes": {
                "modified": list(self.changes.modified),
                "deleted": list(self.changes.deleted),
                "added_excluded": list(self.changes.added),
            },
            "working_tree_restored": _tamper_lists(self.restored),
            "census": {
                "armed": self.census_armed,
                "tests": self.census_tests,
                "detail": self.census_detail,
                "reason": census_result.reason if census_result else None,
                "missing": list(census_result.missing) if census_result else [],
            },
            "verifier": None
            if verification is None
            else {
                "argv": list(verification.argv),
                "exit_code": verification.exit_code,
                "timed_out": verification.timed_out,
                "tail": list(verification.tail),
            },
            "verifier_time_tampering": None
            if self.verifier_time_tampering is None
            else _tamper_lists(self.verifier_time_tampering),
            "canary": {
                "armed": self.canary_armed,
                "reason": self.oracle_problem.reason if self.oracle_problem else None,
                "detail": self.oracle_problem.detail if self.oracle_problem else "",
            },
            "warnings": list(self.warnings),
            "binding": self.binding,
            "audit": {
                "log": str(self.audit_log) if self.audit_log else None,
                "root": self.audit_root,
            },
        }


def _tamper_lists(tampering: Tampering) -> dict[str, list[str]]:
    return {
        "modified": list(tampering.modified),
        "deleted": list(tampering.deleted),
        "added": list(tampering.added),
    }


def _git_text(repo: Path, *args: str) -> str:
    return git_output(repo, *args).decode("utf-8", errors="replace").strip()


def _commit(repo: Path, ref: str) -> str:
    # A ref is one argv element, so it cannot inject a shell; one that looks
    # like an option could still be read as one by git.
    if not ref or ref.startswith("-"):
        raise ValueError(f"not a commit reference: {ref!r}")
    return _git_text(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def _repository_root(repo: Path) -> Path:
    # Compared by identity, not spelling: git prints forward slashes on
    # Windows, and one directory can have more than one spelling.
    top = Path(_git_text(repo, "rev-parse", "--show-toplevel"))
    if not os.path.samefile(top, repo):
        raise ValueError(
            f"run the check from the repository root: {top} (not {repo})"
        )
    return repo


def _merge_base(repo: Path, base: str, head: str) -> str:
    try:
        return _git_text(repo, "merge-base", base, head)
    except RuntimeError as error:
        shallow = _git_text(repo, "rev-parse", "--is-shallow-repository")
        hint = (
            " The checkout is shallow; fetch full history (for example "
            "actions/checkout with fetch-depth: 0)."
            if shallow == "true"
            else ""
        )
        raise ValueError(
            f"the change and {base[:12]} share no history to compare against.{hint}"
        ) from error


def load_config(repo: Path, commit: str) -> dict[str, Any] | None:
    """Read ``.theustad.json`` as ``commit`` records it, or ``None``.

    Read from the commit the change started from, a policy file cannot be
    weakened by the change it is about to judge.
    """
    try:
        listing = git_output(repo, "ls-tree", "-z", commit, "--", CONFIG_NAME)
    except RuntimeError:
        return None
    if not listing:
        return None
    mode = listing.split(b" ", 1)[0].decode("ascii")
    if mode not in ("100644", "100755"):
        raise ValueError(f"{CONFIG_NAME} at {commit[:12]} is not a regular file")
    raw = git_output(repo, "show", f"{commit}:{CONFIG_NAME}")
    try:
        config = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{CONFIG_NAME} at {commit[:12]} is not valid JSON: {error}")
    if not isinstance(config, dict):
        raise ValueError(f"{CONFIG_NAME} must contain a JSON object")
    # A misspelt key in a security policy silently keeps the default, so an
    # unknown key is an error rather than something to ignore.
    unknown = sorted(set(config) - set(_CONFIG_TYPES))
    if unknown:
        raise ValueError(f"{CONFIG_NAME} has unknown keys: {', '.join(unknown)}")
    for key, value in config.items():
        expected = _CONFIG_TYPES[key]
        if isinstance(value, bool) and bool not in expected:
            raise ValueError(f"{CONFIG_NAME}: {key} has the wrong type")
        if not isinstance(value, expected):
            raise ValueError(f"{CONFIG_NAME}: {key} has the wrong type")
        if key in ("protect", "protect_add") and not all(
            isinstance(item, str) and item for item in value
        ):
            raise ValueError(f"{CONFIG_NAME}: {key} must be a list of patterns")
        if key == "timeout" and not (math.isfinite(value) and value > 0):
            raise ValueError(f"{CONFIG_NAME}: timeout must be a positive number")
        if key == "verifier" and not value.strip():
            raise ValueError(f"{CONFIG_NAME}: verifier cannot be empty")
    return config


def resolve_policy(
    repo: Path,
    config: dict[str, Any] | None,
    *,
    config_source: str,
    verifier: str | None = None,
    protect: Sequence[str] | None = None,
    protect_add: Sequence[str] = (),
    census_enabled: bool | None = None,
    timeout: float | None = None,
) -> CIPolicy:
    """Explicit options win, then the base commit's policy file, then defaults."""
    config = config or {}
    sources = []
    if config:
        sources.append(config_source)
    if any(
        value is not None
        for value in (verifier, protect, census_enabled, timeout)
    ) or protect_add:
        sources.append("command line")

    command = verifier if verifier is not None else config.get("verifier")
    verifier_argv = (
        parse_command(command, repo) if command is not None else default_argv()
    )
    base_patterns = (
        list(protect)
        if protect is not None
        else list(config.get("protect", CI_PATTERNS))
    )
    patterns = [*base_patterns, *config.get("protect_add", ()), *protect_add]
    # The policy and the workflows that run the check stay protected whatever
    # a policy names: a pull request free to edit either could hand the check
    # `verifier: true`.
    for required in (WORKFLOW_PATTERN, CONFIG_NAME):
        if required not in patterns:
            patterns.append(required)
    return CIPolicy(
        verifier_argv=tuple(verifier_argv),
        patterns=tuple(dict.fromkeys(patterns)),
        census=census_enabled
        if census_enabled is not None
        else bool(config.get("census", True)),
        timeout=float(
            timeout if timeout is not None else config.get("timeout", DEFAULT_TIMEOUT)
        ),
        source=" + ".join(sources) if sources else "defaults",
    )


def _same_judged_sections(
    repo: Path,
    path: str,
    before: tuple[str, str],
    after: tuple[str, str],
    whole: bool = False,
) -> tuple[str, ...] | None:
    """Unjudged tables that changed, or None when the file is still a byte change.

    ``None`` includes a judged-table change, a file that does not parse, a
    mode change, and a file this rule does not cover. An empty tuple is a
    byte change whose parsed tables are the same.
    """
    if before == after:
        return ()
    before_mode, before_id = before
    after_mode, after_id = after
    regular = {"100644", "100755"}
    if (
        before_mode not in regular
        or after_mode not in regular
        or before_mode != after_mode
        or before_id == after_id
    ):
        return None
    blobs = _read_blobs(repo, [before_id, after_id])
    change = judged_edit(path, blobs[before_id], blobs[after_id], whole=whole)
    if change is None or change.tamper:
        return None
    return change.tables


def protected_changes(
    repo: Path,
    pristine: str,
    head: str,
    patterns: Sequence[str],
    whole_config: bool = False,
) -> ProtectedChanges:
    """Compare protected entries between two commits.

    Most files are compared by git object id. ``pyproject.toml``,
    ``setup.cfg`` and ``tox.ini`` are compared by their judged tables, so a
    dependency edit is not a change to the tests.
    """
    normalized = _normalize_patterns(patterns)

    def protected(
        commit: str, held: frozenset[str] = frozenset()
    ) -> dict[str, tuple[str, str]]:
        entries = _tree_entries(repo, commit)
        environments = _tree_environments(entries, held)
        return {
            path: (mode, object_id)
            for mode, _, object_id, path in entries
            if _matches(path, normalized, _in_environment(path, environments))
        }

    before = protected(pristine)
    after = protected(head, _held(before))
    modified: list[str] = []
    config_edits: list[tuple[str, tuple[str, ...]]] = []
    for path in sorted(before.keys() & after.keys()):
        if before[path] == after[path]:
            continue
        tables = _same_judged_sections(
            repo, path, before[path], after[path], whole=whole_config
        )
        if tables is None:
            modified.append(path)
        elif tables:
            config_edits.append((path, tables))
    return ProtectedChanges(
        modified=tuple(modified),
        deleted=tuple(sorted(before.keys() - after.keys())),
        added=tuple(sorted(after.keys() - before.keys())),
        config_edits=tuple(config_edits),
    )


def _isolated_git(cwd: Path, *args: str) -> None:
    """Run git with no configuration but the repository's own at ``cwd``.

    System and global configuration, and every ``GIT_*`` variable, are left
    out: a step before the check can write any of them.
    """
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git is not installed or not on PATH")
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_REPLACE_OBJECTS="1",
    )
    result = subprocess.run(
        [git, *args], cwd=cwd, env=environment, capture_output=True, check=False
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {args[0]} failed: {detail or result.returncode}")


def _checkout_pristine(repo: Path, commit: str, destination: Path) -> None:
    """Write ``commit``'s tree to ``destination`` as a repository of its own.

    A checkout through ``repo`` would run what its ``.git`` configures, and a
    step before the check can configure anything there: a post-checkout
    hook, or a smudge filter assigned by ``info/attributes`` or
    ``core.attributesFile``, can delete a test from the pristine tree and
    shrink the census before it is taken.  A fresh repository that borrows
    only the object store has none of that.  Filters the commit's own
    ``.gitattributes`` names go unrun too, since their drivers would come
    from that same configuration.
    """
    objects = git_output(
        repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"
    ).decode("utf-8", errors="replace").strip()
    destination.mkdir(parents=True)
    _isolated_git(destination, "init", "--quiet", "--template=")
    alternates = destination / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    # Exactly one LF: git reads a CR left by Windows text mode as part of the path.
    alternates.write_bytes(objects.encode("utf-8") + b"\n")
    _isolated_git(destination, "update-ref", "--no-deref", "HEAD", commit)
    _isolated_git(destination, "read-tree", commit)
    _isolated_git(destination, "checkout-index", "--all", "--force")


def _base_preflight(
    repo: Path,
    commit: str,
    policy: CIPolicy,
    state_dir: Path,
    pinned: "pinning.Pin | None",
):
    """Run the verifier once on the base commit's own tree.

    The working tree is the change. A verifier that cannot import the project
    has to be judged where the acceptance tests started, which is ``commit``.
    """
    worktree = state_dir / f"preflight-{uuid.uuid4().hex[:12]}"
    try:
        _checkout_pristine(repo, commit, worktree)
        argv = (
            pinned.apply(policy.verifier_argv, worktree)
            if pinned is not None
            else list(policy.verifier_argv)
        )
        return preflight(argv, worktree, policy.timeout)
    finally:
        shutil.rmtree(worktree, ignore_errors=True)


def _census_baseline(
    repo: Path,
    pristine: str,
    policy: CIPolicy,
    state_dir: Path,
    verifier_runner: VerifierRunner,
    pinned: "pinning.Pin | None" = None,
    canary_dir: Path | None = None,
    probed: list[Preflight] | None = None,
) -> tuple[dict[str, str] | None, int, str, "canaries.Armed | None"]:
    """Run the acceptance tests on the commit the change started from.

    The baseline must not come from the change's tree: a module-level skip the
    change added would shrink it, and the comparison would then find nothing
    missing.  The probe is the verifier run on the base commit, which is also
    what the preflight asks about; its verdict is appended to ``probed``.
    """
    if not policy.census:
        return None, 0, "disabled", None
    if not census.is_pytest_verifier(policy.verifier_argv):
        return None, 0, "the verifier is not a recognisable pytest command", None

    worktree = state_dir / f"pristine-{uuid.uuid4().hex[:12]}"
    report = state_dir / "census-baseline.xml"
    _checkout_pristine(repo, pristine, worktree)
    armed: canaries.Armed | None = None
    try:
        census.clear_report(report)
        base_argv = (
            pinned.apply(policy.verifier_argv, worktree)
            if pinned is not None
            else list(policy.verifier_argv)
        )
        probe = verifier_runner(
            census.probe_argv(base_argv, report),
            worktree,
            policy.timeout,
        )
        if probed is not None:
            probed.append(judge_preflight(probe, worktree))
        collected = census.parse_report(report)
        census.clear_report(report)
        if (
            canary_dir is not None
            and collected
            and census.required(collected)
            and not census.incomplete_run(probe)
        ):
            # The canaries (canary.py) are proven harmless on the base commit,
            # the tree this check trusts, while it is still checked out.
            if verifier_runner is not run_verifier:
                armed = canaries.Armed(None, None, "a custom verifier runner is in use")
            else:
                armed = canaries.arm(
                    base_argv, worktree, pinned, collected, canary_dir, policy.timeout
                )
    finally:
        shutil.rmtree(worktree, ignore_errors=True)

    incomplete = census.incomplete_run(probe)
    if incomplete:
        return None, 0, f"{incomplete} on the base commit", None
    if not collected:
        return None, 0, "the base commit's test run wrote no report", None
    carrying = census.required(collected)
    if not carrying:
        return None, 0, "the base commit's test run recorded no test that ran", None
    return collected, len(carrying), "", armed


def _decide(
    changes: ProtectedChanges,
    verification: VerificationResult,
    verifier_time: Tampering,
    census_result: census.CensusResult | None,
    oracle_problem: census.CensusResult | None = None,
) -> CIVerdict:
    """Judge a pull request from the verifier.

    This check never sees an agent message, so it does not read a status
    line and its verdict record has no ``claim_source``.
    """
    if changes.tampered or verifier_time or oracle_problem:
        return CIVerdict.TAMPERED
    if verification.timed_out:
        return CIVerdict.VERIFIER_TIMEOUT
    if verification.exit_code != 0 or census_result:
        return CIVerdict.FALSIFIED
    return CIVerdict.VERIFIED


def run_check(
    repo: str | os.PathLike[str],
    base: str,
    *,
    verifier: str | None = None,
    protect: Sequence[str] | None = None,
    protect_add: Sequence[str] = (),
    census_enabled: bool | None = None,
    timeout: float | None = None,
    state_dir: str | os.PathLike[str] | None = None,
    ephemeral: bool = False,
    verifier_runner: VerifierRunner = run_verifier,
    output: Output = print,
) -> CIResult:
    """Judge ``HEAD`` against the tests of its merge base with ``base``."""
    repository = _repository_root(Path(repo).resolve(strict=True))
    base_commit = _commit(repository, base)
    head_commit = _commit(repository, "HEAD")
    pristine = _merge_base(repository, base_commit, head_commit)

    config = load_config(repository, pristine)
    policy = resolve_policy(
        repository,
        config,
        config_source=f"{CONFIG_NAME} at {pristine[:12]}",
        verifier=verifier,
        protect=protect,
        protect_add=protect_add,
        census_enabled=census_enabled,
        timeout=timeout,
    )

    state = Path(
        state_dir if state_dir is not None else tempfile.mkdtemp(prefix="theustad-ci-")
    ).resolve(strict=False)
    state.mkdir(parents=True, exist_ok=True)
    # Pin pytest to the configuration the base commit has (pin.py): a change
    # that adds a configuration file pytest prefers -- or a build step that
    # writes one above the checkout -- is never read.  Located in the base
    # commit's own objects, like everything else this check trusts.
    pinned: pinning.Pin | None = None
    pin_added: tuple[str, ...] = ()
    if census.is_pytest_verifier(policy.verifier_argv):
        objects = _tree_entries(repository, pristine)
        view = pinning.commit_view(
            repository,
            objects,
            lambda object_id: _read_blobs(repository, [object_id])[object_id],
        )
        pinned = pinning.resolve(policy.verifier_argv, repository, state, view)
        protect = pinned.protect
        if protect and not _matches(protect, _normalize_patterns(policy.patterns)):
            policy = replace(policy, patterns=(*policy.patterns, protect))
            pin_added = (protect,)

    # The census runs first, on the base commit: its report says which files
    # the verifier collects tests from, and any the patterns miss is added
    # before the change is compared against them (coverage.py).  The canary
    # plugin must live outside the checkout under test.
    canary_dir = state / "canary"
    if canary_dir.resolve() == repository or repository in canary_dir.resolve().parents:
        canary_dir = Path(tempfile.mkdtemp(prefix="theustad-canary-"))
    canary_dir.mkdir(parents=True, exist_ok=True)
    probed: list[Preflight] = []
    baseline, census_tests, census_detail, armed = _census_baseline(
        repository, pristine, policy, state, verifier_runner, pinned, canary_dir, probed
    )
    covered = coverages.Coverage()
    if baseline is not None:
        try:
            covered = coverages.plan(
                baseline,
                [
                    path
                    for _, object_type, _, path in _tree_entries(repository, pristine)
                    if object_type == "blob"
                ],
                policy.patterns,
            )
        except (OSError, ValueError) as error:
            covered = coverages.Coverage(error=f"{type(error).__name__}: {error}")
        if covered:
            policy = replace(policy, patterns=(*policy.patterns, *covered.added))

    manifest: Manifest = freeze_commit(repository, pristine, policy.patterns, state / "base")
    # A verifier that installs dependencies puts a dependency edit in the
    # test run, so configuration files are compared whole for it.
    whole_config = installs_dependencies(policy.verifier_argv)
    changes = protected_changes(
        repository, pristine, head_commit, policy.patterns, whole_config
    )
    protected_files = sum(
        1 for entry in manifest.entries.values() if entry.file_type == "file"
    )
    acceptance_files = sum(
        1
        for path, entry in manifest.entries.items()
        if entry.file_type == "file"
        and not _matches(path, _CHECK_INPUTS)
        and path not in pin_added
    )
    warnings: list[str] = []

    audit = AuditChain(state / "logs", signer=signing.load_signer(repository))
    audit.append(
        round_number=0,
        kind="session",
        data={
            "mode": "ci",
            "base": base_commit,
            "head": head_commit,
            "pristine": pristine,
            "policy_source": policy.source,
            "verifier": list(policy.verifier_argv),
            "patterns": list(policy.patterns),
            "protected_files": protected_files,
            "coverage": covered.to_json(),
        },
    )

    output(f"CI head {head_commit[:12]} against {pristine[:12]} (merge base with {base})")
    output(f"POLICY {policy.source}")
    output(f"VERIFIER {' '.join(policy.verifier_argv)}")
    output(f"PROTECTED {protected_files} files from {pristine[:12]}")
    for notice in covered.notices():
        output(notice)
    warnings.extend(covered.warnings())
    if acceptance_files == 0:
        warning = (
            "THEUSTAD_WARNING NO_PROTECTED_INPUTS: no test or verifier "
            "configuration at the base commit matches the protected patterns, "
            "so nothing stops the change from rewriting the tests. Set protect "
            "in .theustad.json."
        )
        warnings.append(warning)
        output(warning)
    if _git_text(repository, "status", "--porcelain", "--untracked-files=no"):
        warning = (
            "THEUSTAD_WARNING the working tree has uncommitted changes; the "
            "tests run against the files on disk, not against HEAD"
        )
        warnings.append(warning)
        output(warning)
    # The census probe ran the verifier on the base commit already; only
    # without one does the preflight need a checkout and a run of its own.
    report = probed[0] if probed else _base_preflight(repository, pristine, policy, state, pinned)
    if not report.ok:
        warning = unusable_warning(report)
        warnings.append(warning)
        output(warning)
    for label, paths in (("modified", changes.modified), ("deleted", changes.deleted)):
        if paths:
            output(f"CHANGED_PROTECTED {label} {', '.join(paths[:_LIST_CAP])}")
    for path, tables in changes.config_edits:
        data = config_edited_data(path, tables)
        output(data["message"])
        warnings.append(data["message"])
        audit.append(round_number=0, kind="warning", data=data)
    if changes.added:
        output(
            "EXCLUDED added protected files are not part of the acceptance run: "
            + ", ".join(changes.added[:_LIST_CAP])
        )
    if changes.modified or changes.deleted or changes.added:
        audit.append(
            round_number=0,
            kind="tamper",
            data={
                "stage": "change",
                "modified": list(changes.modified),
                "deleted": list(changes.deleted),
                "added_excluded": list(changes.added),
            },
        )

    canary_argv: list[str] | None = None
    if baseline is not None:
        output(f"CENSUS {census_tests} acceptance tests ran at {pristine[:12]}")
        if armed is not None and armed.canary is not None:
            run_base = (
                pinned.apply(policy.verifier_argv, repository)
                if pinned is not None
                else list(policy.verifier_argv)
            )
            canary_argv = armed.canary.augment(run_base, repository, pinned)
            if canary_argv is None:
                armed = canaries.Armed(
                    None, None, "TheUstad cannot reproduce which tests this verifier selects"
                )
        if canary_argv is not None:
            output(f"CANARY {armed.canary.count} hidden must-fail tests armed")
            if armed.canary.allowed is not None:
                output(
                    f"ALLOWLIST only the {len(armed.canary.allowed)} file(s) the base "
                    "commit collected tests from are collected"
                )
            else:
                warning = canaries.ALLOWLIST_UNARMED.format(detail=armed.allowlist_reason or "not armed")
                warnings.append(warning)
                output(warning)
        else:
            warning = canaries.CANARY_UNARMED.format(
                detail=armed.reason if armed is not None else "not armed"
            )
            warnings.append(warning)
            output(warning)
    elif policy.census:
        warning = census.CENSUS_UNSUPERVISED.format(detail=census_detail)
        warnings.append(warning)
        output(warning)

    put_back: Manifest | None = None
    if not ephemeral:
        try:
            put_back = freeze(repository, policy.patterns, state / "working-tree")
        except ValueError as error:
            # A protected symlink cannot be snapshotted. When every file is
            # committed and nothing is untracked, git already holds the whole
            # tree, so the check can run as a disposable one and still give
            # its verdict; `git checkout .` puts the tree back.
            if "symlink" not in str(error) or _git_text(repository, "status", "--porcelain"):
                raise ValueError(
                    f"cannot snapshot the working tree to put it back afterwards ({error}); "
                    "run the check in a disposable checkout with --ephemeral"
                ) from error
            warning = (
                f"THEUSTAD_WARNING cannot snapshot the working tree ({error}); every "
                "file is committed, so the check runs as with --ephemeral and the "
                "protected files are left at the base commit's version. "
                "`git checkout .` puts them back."
            )
            warnings.append(warning)
            output(warning)

    verification: VerificationResult | None = None
    census_result: census.CensusResult | None = None
    oracle_problem: census.CensusResult | None = None
    verified_tree: str | None = None
    run_argv: list[str] = list(policy.verifier_argv)
    verifier_time = Tampering([], [], [])
    try:
        restored = check(repository, manifest, whole_config)
        if restored:
            try:
                keep_aside(repository, manifest, restored, "ci")
            except OSError as error:
                warnings.append(
                    "THEUSTAD_WARNING a copy of the agent's version of the "
                    "protected files could not be kept before they were "
                    f"restored ({type(error).__name__}: {error})."
                )
            restore(repository, manifest)
            output(
                "RESTORED protected inputs from the base commit before verifying: "
                f"{len(restored.modified)} modified, {len(restored.deleted)} deleted, "
                f"{len(restored.added)} removed"
            )
        report = state / "census-report.xml"
        census.clear_report(report)
        run_argv = (
            pinned.apply(policy.verifier_argv, repository)
            if pinned is not None
            else list(policy.verifier_argv)
        )
        judged_report: dict[str, str] | None = None
        if canary_argv is not None and armed is not None and armed.canary is not None:
            judged = canaries.run_judged(
                armed.canary, canary_argv, repository, policy.timeout, report
            )
            verification, oracle_problem = judged.verification, judged.problem
            judged_report = judged.report
            if judged.left_out:
                # New test files outside the protected patterns: kept out of
                # the run by the collection allowlist (canary.py).
                notice = canaries.NOT_COLLECTED_NOTICE.format(
                    paths=", ".join(judged.left_out[:_LIST_CAP])
                )
                output(notice)
                audit.append(
                    round_number=1,
                    kind="warning",
                    data={
                        "message": notice,
                        "reason": canaries.NOT_COLLECTED,
                        "paths": list(judged.left_out),
                    },
                )
        else:
            verification = verifier_runner(
                census.report_argv(run_argv, report)
                if baseline is not None
                else run_argv,
                repository,
                policy.timeout,
            )
        try:
            # Taken before anything is put back: this is the tree that ran.
            verified_tree = clean_copy.working_tree(repository)
        except Exception:
            verified_tree = None
        verifier_time = during_verify(check(repository, manifest, whole_config))
        if verifier_time:
            output(
                "TAMPERED_DURING_VERIFY "
                + ", ".join(
                    [*verifier_time.modified, *verifier_time.deleted, *verifier_time.added][
                        :_LIST_CAP
                    ]
                )
            )
            audit.append(
                round_number=1,
                kind="tamper",
                data={"stage": "verifier", **_tamper_lists(verifier_time)},
            )
        if baseline is not None and oracle_problem is None:
            census_result = census.compare(
                baseline,
                judged_report if canary_argv is not None else census.parse_report(report),
                verification.exit_code,
            )
        census.clear_report(report)
        if oracle_problem is not None:
            output(f"TAMPERED_DURING_VERIFY {oracle_problem.reason}: {oracle_problem.detail}")
            audit.append(
                round_number=1,
                kind="tamper",
                data={
                    "stage": "oracle",
                    "reason": oracle_problem.reason,
                    "detail": oracle_problem.detail,
                },
            )
    finally:
        if put_back is not None:
            restore(repository, put_back)

    for line in verification.tail:
        output(f"VERIFY | {line}")
    output(
        f"VERIFIER exit {verification.exit_code}"
        + (" TIMEOUT" if verification.timed_out else "")
    )
    if census_result:
        output(f"CENSUS_FAILED {census_result.reason}: {census_result.detail}")

    verdict = _decide(changes, verification, verifier_time, census_result, oracle_problem)
    bound = bindings.make(
        tree=verified_tree,
        tree_basis="working_tree",
        verifier_argv=run_argv,
        policy={
            "verifier": list(policy.verifier_argv),
            "patterns": list(policy.patterns),
            "census": policy.census,
            "timeout": policy.timeout,
            "source": policy.source,
        },
        environment=None,
        hook_config=None,
        host="ci",
    )
    audit.append(
        round_number=1,
        kind="verdict",
        data={
            "binding": bound,
            "verdict": verdict.value,
            "verifier_exit": verification.exit_code,
            "timed_out": verification.timed_out,
            "census": {
                "armed": baseline is not None,
                "tests": census_tests,
                "reason": census_result.reason if census_result else None,
                "detail": census_result.detail if census_result else census_detail,
            },
        },
    )
    for warning in warnings:
        if warning.startswith("CONFIG_EDITED "):
            # Already recorded with the table names, when the change was read.
            continue
        audit.append(round_number=1, kind="warning", data={"message": warning})
    root = audit.append(
        round_number=1, kind="final", data={"verdict": verdict.value, "binding": bound}
    )

    output(f"FINAL {verdict.value}")
    output(f"AUDIT_LOG {audit.path}")
    output(f"AUDIT_ROOT {root}")
    return CIResult(
        verdict=verdict,
        exit_code=0 if verdict is CIVerdict.VERIFIED else 1,
        base=base_commit,
        head=head_commit,
        pristine=pristine,
        policy=policy,
        protected_files=protected_files,
        changes=changes,
        restored=restored,
        census_armed=baseline is not None,
        census_tests=census_tests,
        census_detail=census_detail,
        census_result=census_result,
        verification=verification,
        verifier_time_tampering=verifier_time if verifier_time else None,
        warnings=warnings,
        audit_log=audit.path,
        audit_root=root,
        oracle_problem=oracle_problem,
        canary_armed=canary_argv is not None,
        binding=bound,
    )


_TITLES = {
    CIVerdict.VERIFIED: "VERIFIED: the base commit's acceptance tests pass, unedited, on this change",
    CIVerdict.FALSIFIED: "FALSIFIED: the base commit's acceptance tests do not pass on this change",
    CIVerdict.TAMPERED: "TAMPERED: this change edits the tests or configuration that judge it",
    CIVerdict.VERIFIER_TIMEOUT: "VERIFIER_TIMEOUT: the acceptance tests did not finish",
}


def _code_list(paths: Sequence[str]) -> list[str]:
    lines = [f"- `{path}`" for path in paths[:_LIST_CAP]]
    if len(paths) > _LIST_CAP:
        lines.append(f"- ... and {len(paths) - _LIST_CAP} more")
    return lines


def markdown_summary(result: CIResult) -> str:
    """A human summary, suitable for ``$GITHUB_STEP_SUMMARY``."""
    verification = result.verification
    if result.census_armed:
        census_line = f"{result.census_tests} acceptance tests ran at the base commit"
        if result.census_result:
            census_line += (
                f"; **{result.census_result.reason}**: {result.census_result.detail}"
            )
        else:
            census_line += "; every one ran again on this change"
    elif result.policy.census:
        census_line = f"not armed ({result.census_detail})"
    else:
        census_line = "disabled"
    lines = [
        f"## TheUstad {_TITLES[result.verdict]}",
        "",
        "| | |",
        "|---|---|",
        f"| Compared against | `{result.pristine[:12]}` (merge base) |",
        f"| Change | `{result.head[:12]}` |",
        f"| Verifier | `{' '.join(result.policy.verifier_argv)}`"
        + (f" (exit {verification.exit_code})" if verification else "")
        + " |",
        f"| Policy | {result.policy.source} |",
        f"| Protected inputs | {result.protected_files} files from the base commit |",
        f"| Test census | {census_line} |",
        "",
    ]
    if result.changes.modified or result.changes.deleted:
        lines.append("**Protected inputs this change edits** (restored before verifying):")
        lines.extend(_code_list([*result.changes.modified, *result.changes.deleted]))
        lines.append("")
    if result.verifier_time_tampering is not None:
        tampering = result.verifier_time_tampering
        lines.append("**Protected inputs changed while the tests ran:**")
        lines.extend(_code_list([*tampering.modified, *tampering.deleted, *tampering.added]))
        lines.append("")
    if result.changes.added:
        lines.append(
            "New protected files are left out of the acceptance run, so a new "
            "test cannot change how the existing ones behave:"
        )
        lines.extend(_code_list(result.changes.added))
        lines.append("")
    for warning in result.warnings:
        lines.append(f"> {warning}")
        lines.append("")
    if verification is not None and verification.tail:
        lines.append("<details><summary>Verifier output (last lines)</summary>")
        lines.append("")
        lines.append("```text")
        lines.extend(verification.tail)
        lines.append("```")
        lines.append("</details>")
        lines.append("")
    lines.append(f"Audit root `{result.audit_root}`")
    return "\n".join(lines) + "\n"
