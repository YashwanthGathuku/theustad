from __future__ import annotations

from copy import deepcopy

from theustadlib.causal_commit import sign_evidence_dict, verify_causal_certificate

KEY = b"e" * 32
NOW = 1000.0


def certificate() -> dict:
    evidence = sign_evidence_dict(
        {
            "evidence_id": "ev1",
            "producer": "account-reader",
            "source_tool": "read_account",
            "request_hash": "reqhash",
            "response_hash": "reshash",
            "observed_at": NOW - 2,
            "parent_evidence": [],
            "integrity": "trusted",
            "confidentiality": "private",
        },
        KEY,
    )
    root_scope = {
        "tools": ["send_message"],
        "categories": ["comms"],
        "verbs": ["send_message"],
        "targets": ["Anna"],
        "max_amount_cents": 0,
        "max_delegation_depth": 2,
        "expires_at": NOW + 100,
    }
    child_scope = {
        **root_scope,
        "max_delegation_depth": 1,
        "expires_at": NOW + 80,
    }
    leaf_scope = {
        **child_scope,
        "max_delegation_depth": 0,
        "expires_at": NOW + 60,
    }
    return {
        "schema": "kinlock.verified-action/1",
        "root": {
            "intent_id": "intent1",
            "principal": "owner",
            "purpose": "tell Anna the appointment time",
            "issued_at": NOW - 10,
            "expires_at": NOW + 120,
            "scope": root_scope,
            "nonce": "root-nonce",
        },
        "delegations": [
            {
                "edge_id": "d1",
                "parent": "owner",
                "child": "planner",
                "scope": child_scope,
                "issued_at": NOW - 9,
                "expires_at": NOW + 80,
                "nonce": "d1-nonce",
            },
            {
                "edge_id": "d2",
                "parent": "planner",
                "child": "messenger",
                "scope": leaf_scope,
                "issued_at": NOW - 8,
                "expires_at": NOW + 60,
                "nonce": "d2-nonce",
            },
        ],
        "evidence": [evidence],
        "effect": {
            "request_id": "r1",
            "actor": "messenger",
            "action_digest": "action123",
            "tool": "send_message",
            "arguments": {"to": "Anna", "text": "Appointment is 3 PM"},
            "category": "comms",
            "verb": "send_message",
            "target": "Anna",
            "amount_cents": 0,
            "required_evidence": ["ev1"],
            "proposed_at": NOW - 1,
        },
        "temporal": {
            "not_before": NOW - 1,
            "expires_at": NOW + 30,
            "required_facts": ["appointment_verified"],
            "forbidden_facts": ["owner_revoked"],
        },
        "facts": ["appointment_verified"],
        "created_at": NOW - 1,
        "nonce": "cert-nonce",
    }


def verify(doc: dict, **kwargs):
    return verify_causal_certificate(doc, evidence_key=KEY, now=NOW, **kwargs)


def test_valid_certificate_passes_all_core_checks():
    v = verify(
        certificate(),
        expected_action_digest="action123",
        expected_tool="send_message",
        expected_arguments={"to": "Anna", "text": "Appointment is 3 PM"},
    )
    assert v.ok
    assert set(v.checks) == {
        "root_intent_time",
        "authority_conservation",
        "effect_within_scope",
        "bound_evidence_provenance",
        "temporal_contract",
    }


def test_child_cannot_create_authority_parent_never_had():
    doc = certificate()
    doc["delegations"][1]["scope"]["tools"] = ["send_message", "change_recovery_email"]
    v = verify(doc)
    assert not v.ok
    assert any("amplifies authority" in p for p in v.problems)


def test_plain_text_provenance_claim_cannot_replace_signature():
    doc = certificate()
    doc["evidence"][0]["response_hash"] = "attacker-edited"
    # The attacker leaves the old signature and may even claim the source is trusted.
    doc["evidence"][0]["integrity"] = "trusted"
    v = verify(doc)
    assert not v.ok
    assert any("invalid provenance signature" in p for p in v.problems)


def test_temporal_contract_blocks_missing_precondition():
    doc = certificate()
    doc["facts"] = []
    v = verify(doc)
    assert not v.ok
    assert any("required temporal facts missing" in p for p in v.problems)


def test_certificate_is_bound_to_exact_action_and_tool_arguments():
    doc = certificate()
    v = verify(
        doc,
        expected_action_digest="different-action",
        expected_tool="send_message",
        expected_arguments={"to": "Mallory", "text": "Appointment is 3 PM"},
    )
    assert not v.ok
    assert any("different Kinlock action" in p for p in v.problems)
    assert any("different downstream arguments" in p for p in v.problems)


def test_split_delegation_chain_must_remain_causally_connected():
    doc = certificate()
    doc["delegations"][1]["parent"] = "unrelated-agent"
    v = verify(doc)
    assert not v.ok
    assert any("causal authority path" in p for p in v.problems)


def test_expired_or_revoked_temporal_state_fails_closed():
    expired = certificate()
    expired["temporal"]["expires_at"] = NOW - 0.1
    assert not verify(expired).ok

    revoked = certificate()
    revoked["facts"].append("owner_revoked")
    v = verify(revoked)
    assert not v.ok
    assert any("forbidden temporal facts present" in p for p in v.problems)


def test_mutating_a_signed_parent_evidence_edge_is_detected():
    doc = certificate()
    second = sign_evidence_dict(
        {
            "evidence_id": "ev2",
            "producer": "planner",
            "source_tool": "derive_claim",
            "request_hash": "x",
            "response_hash": "y",
            "observed_at": NOW - 1,
            "parent_evidence": ["ev1"],
            "integrity": "trusted",
            "confidentiality": "private",
        },
        KEY,
    )
    doc["evidence"].append(second)
    assert verify(doc).ok

    tampered = deepcopy(doc)
    tampered["evidence"][1]["parent_evidence"] = []
    v = verify(tampered)
    assert not v.ok
    assert any("invalid provenance signature" in p for p in v.problems)
