"""Signed audit-chain heads: the Ed25519 writer in theustadlib.chain, the key
handling in theustadlib.signing, and the independent check in verify_chain.py."""

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import theustad
from theustadlib import chain, signing
from theustadlib.chain import AuditChain, Signer, verify_signed

ROOT = Path(__file__).parents[1]
VERIFY_CHAIN = ROOT / "verify_chain.py"
START = datetime(2026, 10, 27, 14, 0, tzinfo=timezone.utc)

# RFC 8032, section 7.1, tests 1 and 2.
RFC_VECTORS = [
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
]


def _clock():
    ticks = iter(range(10_000))
    return lambda: START + timedelta(seconds=next(ticks))


def _keys(tmp_path, name="key"):
    private, public = chain.generate_key(tmp_path / "keys" / name)
    return Signer.from_file(private), public


def _log(directory, signer, records=4):
    audit = AuditChain(directory, clock=_clock(), signer=signer)
    for n in range(records):
        audit.append(round_number=n, kind="verdict", data={"n": n})
    return audit


def _oracle(path, public=None):
    argv = [sys.executable, "-E", "-s", str(VERIFY_CHAIN), str(path)]
    if public is not None:
        argv += ["--public-key", str(public)]
    return subprocess.run(argv, capture_output=True, text=True, check=False)


@pytest.mark.parametrize("seed, public, message, signature", RFC_VECTORS)
def test_rfc_8032_vectors_sign_and_verify_in_both_implementations(
    seed, public, message, signature
):
    seed, public, message, signature = (bytes.fromhex(v) for v in (seed, public, message, signature))
    assert chain.ed25519_public_key(seed) == public
    assert chain.ed25519_sign(seed, message) == signature
    assert chain.ed25519_verify(public, message, signature)
    assert not chain.ed25519_verify(public, message + b"x", signature)

    sys.path.insert(0, str(ROOT))
    try:
        import verify_chain
    finally:
        sys.path.remove(str(ROOT))
    assert verify_chain.ed25519_ok(public, message, signature)
    assert not verify_chain.ed25519_ok(public, message, signature[:63] + bytes([signature[63] ^ 1]))


def test_signatures_match_the_cryptography_package_when_it_is_installed():
    ed = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    seed = bytes(range(32))
    key = ed.Ed25519PrivateKey.from_private_bytes(seed)
    key.public_key().verify(chain.ed25519_sign(seed, b"head"), b"head")


def test_a_signed_log_verifies_with_only_the_public_key(tmp_path):
    signer, public = _keys(tmp_path)
    audit = _log(tmp_path / "logs", signer)

    count, root, head = verify_signed(audit.path, chain.load_public_key(public))
    assert (count, root, head["seq"]) == (4, audit.root, 3)
    sidecar = json.loads(chain.signature_path(audit.path).read_text())
    assert sidecar["key_id"] == signer.key_id and sidecar["hash"] == audit.root

    result = _oracle(audit.path, public)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [
        f"SIGNED: head seq 3 verified with key {signer.key_id}",
        f"VALID: 4 records, root {audit.root}",
    ]


def test_a_resumed_chain_keeps_the_sidecar_on_its_newest_head(tmp_path):
    signer, public = _keys(tmp_path)
    audit = _log(tmp_path / "logs", signer, records=2)
    resumed = AuditChain.resume(audit.path, signer=signer)
    resumed.append(round_number=9, kind="final", data={})
    assert verify_signed(audit.path, chain.load_public_key(public))[0] == 3
    assert _oracle(audit.path, public).returncode == 0


def test_a_tail_truncated_log_is_refused(tmp_path):
    signer, public = _keys(tmp_path)
    audit = _log(tmp_path / "logs", signer)
    lines = audit.path.read_bytes().splitlines(keepends=True)
    audit.path.write_bytes(b"".join(lines[:-1]))

    chain.verify(audit.path)  # the hash chain alone still recomputes
    with pytest.raises(ValueError, match="signed head is seq 3"):
        verify_signed(audit.path, chain.load_public_key(public))
    result = _oracle(audit.path, public)
    assert result.returncode == 1
    assert "signed head is seq 3" in result.stdout


def test_records_appended_after_the_last_signature_are_refused(tmp_path):
    signer, public = _keys(tmp_path)
    audit = _log(tmp_path / "logs", signer)
    AuditChain.resume(audit.path).append(round_number=9, kind="final", data={})

    with pytest.raises(ValueError, match="signed head"):
        verify_signed(audit.path, chain.load_public_key(public))
    assert _oracle(audit.path, public).returncode == 1


def test_a_log_rewritten_and_signed_with_another_key_is_refused(tmp_path):
    signer, public = _keys(tmp_path)
    original = _log(tmp_path / "logs", signer)
    forger, _ = _keys(tmp_path, "forged")
    forged = _log(tmp_path / "forged-logs", forger, records=2)
    original.path.write_bytes(forged.path.read_bytes())
    chain.signature_path(original.path).write_bytes(
        chain.signature_path(forged.path).read_bytes()
    )

    with pytest.raises(ValueError, match="not the trusted key"):
        verify_signed(original.path, chain.load_public_key(public))
    result = _oracle(original.path, public)
    assert result.returncode == 1 and "not the trusted key" in result.stdout


def test_a_forged_signature_claiming_the_trusted_key_id_is_refused(tmp_path):
    signer, public = _keys(tmp_path)
    audit = _log(tmp_path / "logs", signer)
    sidecar = chain.signature_path(audit.path)
    head = json.loads(sidecar.read_text())
    head["sig"] = "00" * 64
    sidecar.write_text(json.dumps(head))

    with pytest.raises(ValueError, match="does not verify"):
        verify_signed(audit.path, chain.load_public_key(public))
    assert "does not verify" in _oracle(audit.path, public).stdout


def test_a_missing_signature_is_refused_when_a_key_is_trusted(tmp_path):
    signer, public = _keys(tmp_path)
    audit = _log(tmp_path / "logs", signer)
    chain.signature_path(audit.path).unlink()

    with pytest.raises(ValueError, match="unsigned"):
        verify_signed(audit.path, chain.load_public_key(public))
    result = _oracle(audit.path, public)
    assert result.returncode == 1 and "unsigned" in result.stdout


def test_unsigned_mode_writes_no_sidecar_and_says_unsigned(tmp_path):
    audit = _log(tmp_path / "logs", None)
    assert not chain.signature_path(audit.path).exists()

    result = _oracle(audit.path)
    assert result.returncode == 0
    assert result.stdout.strip() == f"VALID: 4 records, root {audit.root}"
    assert "UNSIGNED" in result.stderr
    assert "SIGNED:" not in result.stdout


def test_key_files_are_private_and_never_overwritten(tmp_path):
    private, public = chain.generate_key(tmp_path / "k" / "audit_signing.key")
    if os.name == "posix":
        assert stat.S_IMODE(private.stat().st_mode) == 0o600
    assert public.read_text().startswith("theustad-ed25519 ")
    with pytest.raises(FileExistsError):
        chain.generate_key(private)


def test_no_configured_key_runs_unsigned(tmp_path, monkeypatch):
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "home"))
    assert signing.load_signer() is None
    assert signing.trusted_public_key() is None


def test_a_named_but_missing_key_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("THEUSTAD_SIGNING_KEY", str(tmp_path / "absent.key"))
    with pytest.raises(ValueError, match="cannot read key file"):
        signing.load_signer()


def test_a_key_inside_the_repository_is_refused(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    chain.generate_key(repo / ".keys" / "k")
    monkeypatch.setenv("THEUSTAD_SIGNING_KEY", str(repo / ".keys" / "k"))
    with pytest.raises(ValueError, match="outside the repository"):
        signing.load_signer(repo)


def _repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok(): assert True\n")
    return repo


def test_enroll_creates_the_key_outside_the_repo_and_status_reports_it(
    tmp_path, monkeypatch, capsys
):
    repo = _repo(tmp_path)
    home = tmp_path / "external"
    monkeypatch.setenv("THEUSTAD_HOME", str(home))

    assert theustad.main(["enroll", "--repo", str(repo), "--no-census"]) == 0
    out = capsys.readouterr().out
    key = home / "keys" / "audit_signing.key"
    assert key.is_file() and Path(str(key) + ".pub").is_file()
    assert f"SIGNING created ed25519 key " in out and str(key) in out
    if os.name == "posix":
        assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700

    assert theustad.main(["status", "--repo", str(repo)]) == 0
    assert "SIGNING on ed25519 key" in capsys.readouterr().out


def test_enroll_no_signing_reports_unsigned(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))

    assert theustad.main(["enroll", "--repo", str(repo), "--no-census", "--no-signing"]) == 0
    out = capsys.readouterr().out
    assert "SIGNING off (UNSIGNED audit logs" in out
    assert not (tmp_path / "external" / "keys").exists()


def test_verify_chain_cli_checks_signatures_with_the_configured_key(
    tmp_path, monkeypatch, capsys
):
    from theustadlib import enrollment

    repo = _repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    signing.ensure_key()
    signer = signing.load_signer(repo)
    audit = _log(enrollment.repository_state_dir(repo) / "logs", signer)
    monkeypatch.setattr(enrollment, "audit_paths", lambda _repo: [audit.path])

    assert theustad.main(["verify-chain", "--repo", str(repo)]) == 0
    assert f"(SIGNED head seq 3, key {signer.key_id})" in capsys.readouterr().out

    lines = audit.path.read_bytes().splitlines(keepends=True)
    audit.path.write_bytes(b"".join(lines[:2]))
    assert theustad.main(["verify-chain", "--repo", str(repo)]) == 2
    assert "BROKEN" in capsys.readouterr().err


def test_verify_chain_cli_without_a_key_warns_unsigned(tmp_path, monkeypatch, capsys):
    from theustadlib import enrollment

    repo = _repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    audit = _log(tmp_path / "logs", None)
    monkeypatch.setattr(enrollment, "audit_paths", lambda _repo: [audit.path])

    assert theustad.main(["verify-chain", "--repo", str(repo)]) == 0
    captured = capsys.readouterr()
    assert "(UNSIGNED: hash chain only)" in captured.out
    assert "WARNING UNSIGNED audit logs" in captured.err


def test_a_guard_session_signs_its_log_with_the_configured_key(tmp_path, monkeypatch):
    """The in-process Guard is one of the call sites that must pass the signer."""
    import shlex

    from theustadlib.guard import Guard

    repo = _repo(tmp_path)
    key, public = chain.generate_key(tmp_path / "outside" / "audit_signing.key")
    monkeypatch.setenv("THEUSTAD_SIGNING_KEY", str(key))
    verifier = shlex.join([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"])
    with Guard(repo, verifier=verifier, state_dir=tmp_path / "state") as guard:
        guard.check("All tests pass.")

    result = _oracle(guard.audit_path, public)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SIGNED: head seq" in result.stdout
