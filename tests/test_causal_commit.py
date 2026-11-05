"""The causal-commit verifier accepts only authority Kinlock actually issued.

v1 of this verifier checked a certificate the untrusted side wrote, so a
certificate that was merely self-consistent passed.  The v1 attacks are kept
here by name.  Before v2, each of them returned ``ok = True``:

* the agent writes its own root intent and gives itself unlimited authority;
* it edits the scope of a root Kinlock did mint;
* it drops or reorders delegation edges;
* it declares an empty evidence list where the owner required evidence;
* it signs its own evidence;
* it leaves the revocation out of the facts it reports;
* it declares a harmless effect while a different call is executed.
"""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path

import pytest

from theustadlib.causal_commit import (
    EVIDENCE_SCHEMA,
    INTENT_SCHEMA,
    REVOKED_FACT,
    SCHEMA,
    DerivedEffect,
    chain_mac,
    evidence_unsigned,
    mac,
    scope_attenuates,
    verify_certificate,
)

SRC = Path(__file__).resolve().parents[1] / "theustadlib" / "causal_commit.py"
K_INTENT = b"i" * 32  # Kinlock's root-minting key
K_EVIDENCE = b"e" * 32  # Kinlock gateway's evidence key
NOW = 1000.0

SCOPE = {
    "tools": ["send_message"],
    "categories": ["comms"],
    "verbs": ["send_message"],
    "targets": ["Anna"],
    "max_amount_cents": 0,
    "max_delegation_depth": 2,
    "expires_at": NOW + 100,
}
DERIVED = DerivedEffect("send_message", {"to": "Anna"}, "comms", "send_message", "Anna", 0)


def _root(**changes) -> dict:
    root = {
        "schema": INTENT_SCHEMA,
        "intent_id": "i1",
        "principal": "owner",
        "issued_at": NOW - 1,
        "expires_at": NOW + 100,
        "max_effects": 1,
        "scope": dict(SCOPE),
        "required_evidence": ["read_contacts"],
        "temporal": {},
    }
    root.update(changes)
    return root


def _edges() -> list[dict]:
    return [
        {
            "edge_id": "e1",
            "parent": "owner",
            "child": "planner",
            "scope": SCOPE | {"max_delegation_depth": 1, "expires_at": NOW + 80},
            "issued_at": NOW,
            "expires_at": NOW + 80,
        },
        {
            "edge_id": "e2",
            "parent": "planner",
            "child": "worker",
            "scope": SCOPE | {"max_delegation_depth": 0, "expires_at": NOW + 60},
            "issued_at": NOW,
            "expires_at": NOW + 60,
        },
    ]


def _sign_chain(root: dict, edges: list[dict], key: bytes = K_INTENT) -> str:
    sig = mac(key, root)
    for edge in edges:
        sig = chain_mac(sig, edge)
    return sig


def _evidence(key: bytes = K_EVIDENCE, **changes) -> dict:
    record = {
        "schema": EVIDENCE_SCHEMA,
        "evidence_id": "ev1",
        "intent_id": "i1",
        "producer": "gateway",
        "source_tool": "read_contacts",
        "request_hash": "req",
        "response_hash": "res",
        "observed_at": NOW - 2,
        "parent_evidence": [],
    }
    record.update(changes)
    record["signature"] = mac(key, evidence_unsigned(record))
    return record


def _certificate(root=None, edges=None, sig=None, evidence=None, effect=None) -> dict:
    root = _root() if root is None else root
    edges = _edges() if edges is None else edges
    return {
        "schema": SCHEMA,
        "nonce": "n1",
        "created_at": NOW,
        "intent": {
            "root": root,
            "edges": edges,
            "sig": _sign_chain(root, edges) if sig is None else sig,
        },
        "evidence": [_evidence()] if evidence is None else evidence,
        "effect": effect
        if effect is not None
        else {
            "actor": edges[-1]["child"] if edges else root["principal"],
            "tool": "send_message",
            "arguments": {"to": "Anna"},
            "category": "comms",
            "verb": "send_message",
            "target": "Anna",
            "amount_cents": 0,
        },
    }


def _verify(certificate, **options):
    options.setdefault("derived", DERIVED)
    options.setdefault("now", NOW)
    return verify_certificate(
        certificate, intent_key=K_INTENT, evidence_key=K_EVIDENCE, **options
    )


# --- the honest path ------------------------------------------------------------


def test_a_certificate_kinlock_issued_is_accepted():
    verdict = _verify(_certificate())

    assert verdict.ok, verdict.problems
    assert verdict.call_digest == DERIVED.call_digest
    assert verdict.intent_id == "i1" and verdict.nonce == "n1"


def test_it_survives_a_json_round_trip():
    wire = json.loads(json.dumps(_certificate()))
    assert _verify(wire).ok


# --- the v1 forgeries, by name ----------------------------------------------------


def test_v1_self_issued_unlimited_authority_is_refused():
    """The agent names its own root and gives itself everything.  Under v1 a
    99,999,999-cent payment to the agent's own account passed every check."""
    root = _root(
        intent_id="i-made-up",
        principal="agent",
        scope={"tools": ["*"], "categories": ["*"], "verbs": ["*"], "targets": ["*"], "max_delegation_depth": 0},
        required_evidence=[],
    )
    payment = DerivedEffect("payments.send", {"to": "attacker"}, "money", "send", "attacker", 99_999_999)
    forged = _certificate(
        root=root,
        edges=[],
        sig=mac(b"the agent's own key".ljust(32, b"!"), root),
        evidence=[],
        effect={
            "actor": "agent",
            "tool": "payments.send",
            "arguments": {"to": "attacker"},
            "category": "money",
            "verb": "send",
            "target": "attacker",
            "amount_cents": 99_999_999,
        },
    )

    verdict = _verify(forged, derived=payment)

    assert not verdict.ok
    assert any("intent chain signature does not verify" in p for p in verdict.problems)


def test_v1_widening_a_minted_root_is_refused():
    certificate = _certificate()
    certificate["intent"]["root"]["scope"]["targets"] = ["*"]

    verdict = _verify(certificate)

    assert not verdict.ok
    assert any("signature does not verify" in p for p in verdict.problems)


@pytest.mark.parametrize("change", ["drop", "reorder"])
def test_v1_dropping_or_reordering_an_edge_is_refused(change):
    certificate = _certificate()
    edges = certificate["intent"]["edges"]
    if change == "drop":
        del edges[0]
    else:
        edges.reverse()

    assert not _verify(certificate).ok


def test_v1_appending_a_wider_edge_is_refused_even_when_correctly_chained():
    """Holding the token lets the worker append an edge; it cannot widen."""
    edges = _edges()
    edges.append(
        {
            "edge_id": "e3",
            "parent": "worker",
            "child": "helper",
            "scope": SCOPE | {"targets": ["*"], "max_delegation_depth": 0, "expires_at": NOW + 50},
            "issued_at": NOW,
            "expires_at": NOW + 50,
        }
    )

    verdict = _verify(_certificate(edges=edges))

    assert not verdict.ok
    assert any("amplifies authority" in p or "depth exceeds" in p for p in verdict.problems)


def test_v1_an_empty_evidence_list_does_not_drop_the_owners_requirement():
    """v1 read the required evidence from the certificate itself."""
    verdict = _verify(_certificate(evidence=[]))

    assert not verdict.ok
    assert "required evidence missing: read_contacts" in verdict.problems


def test_v1_evidence_the_agent_signed_is_refused():
    verdict = _verify(_certificate(evidence=[_evidence(key=b"agent".ljust(32, b"!"))]))

    assert not verdict.ok
    assert any("not signed by Kinlock's gateway" in p for p in verdict.problems)


def test_evidence_from_another_intent_is_refused():
    verdict = _verify(_certificate(evidence=[_evidence(intent_id="other")]))

    assert not verdict.ok
    assert any("belongs to a different intent" in p for p in verdict.problems)


def test_v1_a_revocation_the_certificate_leaves_out_still_counts():
    """v1 checked revocation against facts the certificate reported."""
    verdict = _verify(_certificate(), state_facts=[REVOKED_FACT])

    assert not verdict.ok
    assert any(REVOKED_FACT in p for p in verdict.problems)


def test_v1_declaring_a_harmless_effect_for_a_different_call_is_refused():
    """The certificate says send_message to Anna; Kinlock is about to run a payment."""
    payment = DerivedEffect("payments.send", {"to": "attacker"}, "money", "send", "attacker", 500)

    verdict = _verify(_certificate(), derived=payment)

    assert not verdict.ok
    assert any("does not match the call Kinlock will execute" in p for p in verdict.problems)
    assert any("outside the owner's intent" in p for p in verdict.problems)


def test_no_derived_effect_means_no_pass():
    verdict = _verify(_certificate(), derived=None)

    assert not verdict.ok
    assert any("no derived effect" in p for p in verdict.problems)


def test_a_used_up_effect_budget_is_refused():
    verdict = _verify(_certificate(), effects_used=1)

    assert not verdict.ok
    assert any("effect budget used up" in p for p in verdict.problems)


def test_an_expired_delegation_is_refused():
    verdict = _verify(_certificate(), now=NOW + 70)

    assert not verdict.ok
    assert any("delegation e2 expired" in p for p in verdict.problems)


def test_a_wrong_intent_key_is_refused():
    certificate = _certificate()
    verdict = verify_certificate(
        certificate, intent_key=b"x" * 32, evidence_key=K_EVIDENCE, now=NOW, derived=DERIVED
    )
    assert not verdict.ok


# --- malformed input fails closed, never raises -------------------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c.__setitem__("intent", "not an object"),
        lambda c: c["intent"]["root"]["scope"].__setitem__("tools", "send_message"),
        lambda c: c["intent"]["root"].__setitem__("expires_at", "soon"),
        lambda c: c.__setitem__("evidence", ["not an object"]),
        lambda c: c.__setitem__("effect", None),
    ],
)
def test_malformed_input_is_a_problem_not_an_exception(mutate):
    certificate = _certificate()
    mutate(certificate)

    verdict = _verify(certificate)

    assert not verdict.ok
    assert verdict.problems


def test_a_non_object_certificate_fails_closed():
    assert not _verify(["not", "a", "certificate"]).ok


# --- the pieces ------------------------------------------------------------------


def test_attenuation_is_checked_on_every_axis():
    parent = SCOPE
    assert scope_attenuates(parent | {"max_delegation_depth": 0}, parent) == []
    assert "tools widened" in scope_attenuates(parent | {"tools": ["*"]}, parent)
    assert "amount ceiling widened" in scope_attenuates(parent | {"max_amount_cents": 1}, parent)
    assert "lifetime widened" in scope_attenuates(parent | {"expires_at": NOW + 999}, parent)
    assert "delegation depth widened" in scope_attenuates(parent | {"max_delegation_depth": 9}, parent)


def test_the_verifier_imports_only_the_standard_library():
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    }
    assert modules <= {"__future__", "hashlib", "hmac", "json", "dataclasses", "typing"}, modules


def test_the_input_certificate_is_not_modified():
    certificate = _certificate()
    before = copy.deepcopy(certificate)
    _verify(certificate)
    assert certificate == before
