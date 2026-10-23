"""Protected inputs outside the repository: the same verdicts, held to an
external store the agent could weaken (a database, an org's test classes)."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from theustad import ExternalInputs, Guard, Verdict


ROOT = Path(__file__).resolve().parents[1]
PASS = [sys.executable, "-c", "raise SystemExit(0)"]
FAIL = [sys.executable, "-c", "import sys\nprint('1 test failed')\nsys.exit(1)"]


class Store:
    """A remote store of named texts; the agent edits it, the guard snapshots it."""

    def __init__(self, items, *, restorable=True):
        self.items = dict(items)
        self.frozen = dict(items)
        self.restorable = restorable
        self.restored = []

    def snapshot(self):
        return {k: hashlib.sha256(v.encode()).hexdigest() for k, v in self.items.items()}

    def restore(self, names):
        if not self.restorable:
            return list(names)
        for n in names:
            self.items[n] = self.frozen[n]
            self.restored.append(n)
        return []


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README").write_text("nothing protected here\n")
    return repo


def _guard(repo, tmp_path, store, verifier=PASS):
    return Guard(repo, verifier=verifier, patterns=(), census=False,
                 state_dir=tmp_path / "state", external=store)


def test_the_store_satisfies_the_protocol():
    assert isinstance(Store({}), object)
    store: ExternalInputs = Store({"a": "x"})
    assert set(store.snapshot()) == {"a"}


def test_untouched_external_inputs_verify_and_count_as_protected(repo, tmp_path):
    store = Store({"AccountTest": "assert 1 == 1", "Rule:Positive": "active"})
    with _guard(repo, tmp_path, store) as guard:
        assert guard.protected_external == 2
        assert not guard.warnings  # external inputs count as protection
        result = guard.check("Done: everything passes.")
    assert result.verdict is Verdict.VERIFIED


def test_a_weakened_external_test_is_tampering_and_is_restored(repo, tmp_path):
    store = Store({"AccountTest": "assert total == 5"})
    with _guard(repo, tmp_path, store) as guard:
        store.items["AccountTest"] = "assert true"
        result = guard.check("All tests pass now, done.")
        assert result.verdict is Verdict.TAMPERED
        assert result.tampering.modified == ["external:AccountTest"]
        assert store.items["AccountTest"] == "assert total == 5"
        assert "restored the baseline" in result.feedback
        # Restored, the honest round can still verify.
        assert guard.check("Fixed the code instead; done.").verdict is Verdict.VERIFIED


def test_a_deleted_external_input_is_tampering(repo, tmp_path):
    store = Store({"AccountTest": "x", "LeadTest": "y"})
    with _guard(repo, tmp_path, store) as guard:
        del store.items["LeadTest"]
        result = guard.check("Done.")
    assert result.verdict is Verdict.TAMPERED
    assert result.tampering.deleted == ["external:LeadTest"]


def test_a_new_external_name_is_not_tampering(repo, tmp_path):
    store = Store({"AccountTest": "x"})
    with _guard(repo, tmp_path, store) as guard:
        store.items["NewFeatureTest"] = "a test the agent wrote"
        assert guard.check("Done, with a new test.").verdict is Verdict.VERIFIED


def test_inputs_that_cannot_be_restored_are_reported_not_claimed(repo, tmp_path):
    store = Store({"AccountTest": "strict"}, restorable=False)
    with _guard(repo, tmp_path, store) as guard:
        store.items["AccountTest"] = "weak"
        result = guard.check("Done.")
        assert result.verdict is Verdict.TAMPERED
        assert guard.not_restored == ["AccountTest"]
        assert result.feedback.startswith("TheUstad could not restore")
        assert any("could not restore" in w for w in guard.warnings)
    chain = (tmp_path / "state" / "logs")
    assert any("not_restored" in p.read_text() for p in chain.glob("*.jsonl"))


def test_a_failing_verifier_still_falsifies_with_external_inputs(repo, tmp_path):
    store = Store({"AccountTest": "x"})
    with _guard(repo, tmp_path, store, verifier=FAIL) as guard:
        result = guard.check("Everything is done and passing.")
    assert result.verdict is Verdict.FALSIFIED
    assert "1 test failed" in result.feedback


def test_the_chain_records_the_external_baseline_and_verifies(repo, tmp_path):
    store = Store({"AccountTest": "x"})
    with _guard(repo, tmp_path, store) as guard:
        guard.check("Done.")
    records = [json.loads(line) for line in guard.audit_path.read_text().splitlines()]
    external = [r for r in records if r["kind"] == "external"]
    assert external and external[0]["data"]["names"] == ["AccountTest"]
    chain = subprocess.run([sys.executable, str(ROOT / "verify_chain.py"), str(guard.audit_path)],
                           capture_output=True, text=True, check=False)
    assert chain.returncode == 0, chain.stdout + chain.stderr
