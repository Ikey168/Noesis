"""NOESIS-02: agent writes to memory need a verified Praxis receipt or a quarantine namespace."""

from __future__ import annotations

import duckdb
import pytest

from src.kb.artifacts import ArtifactGraph
from src.kb.memory_ledger import LedgerError, MemoryLedger
from src.kb.memory_receipts import AGENT_SCOPE, assertions_digest, sign

KEY = b"shared-praxis-noesis-receipt-key"
AGENT = {"knowledge:memory:read", "knowledge:memory:write", AGENT_SCOPE, "namespace:owner:write",
         "namespace:quarantine:owner:write"}
EXPLORER = {"knowledge:memory:read", AGENT_SCOPE, "namespace:owner:read"}
READER = {"knowledge:memory:read", "namespace:owner:read"}
ASSERTIONS = [{"subject_entity": "project:modulo", "predicate": "status", "object_value": "shipping",
               "source_locator": "noesis:doc/42#p3"}]


def receipt(process_id="praxis-p1", assertions=ASSERTIONS, key=KEY):
    body = {"process_id": process_id, "attempt_id": "a1", "contract_hash": "c" * 64, "snapshot_digest": "s" * 64,
            "assertions_digest": assertions_digest(assertions), "issued_at_ms": 1_000}
    return {**body, "signature": sign(body, key)}


def batch(namespace="owner", praxis_receipt=None, process_id="praxis-p1", batch_id="b1"):
    envelope = {"namespace": namespace, "batch_id": batch_id, "idempotency_key": "k-" + batch_id,
                "praxis_process_id": process_id, "assertions": ASSERTIONS}
    if praxis_receipt is not None:
        envelope["praxis_receipt"] = praxis_receipt
    return envelope


def commit(ledger, envelope, scopes=AGENT):
    preview = ledger.preview(envelope, scopes=scopes)
    return ledger.commit(envelope, preview["approval_hash"], scopes=scopes, recorded_at_ms=5_000)


@pytest.fixture
def ledger():
    return MemoryLedger(duckdb.connect(":memory:"), receipt_key=KEY)


def rows(ledger, namespace="owner"):
    scopes = {"knowledge:memory:read", f"namespace:{namespace}:read"}
    return ledger.query(namespace, scopes=scopes)["assertions"]


def test_an_agent_without_a_receipt_cannot_write_the_owner_namespace(ledger):
    with pytest.raises(LedgerError) as caught:
        commit(ledger, batch())
    assert caught.value.code == "praxis_receipt_required"
    assert rows(ledger) == []


def test_a_read_or_explore_agent_token_cannot_write_at_all(ledger):
    with pytest.raises(LedgerError) as caught:
        commit(ledger, batch(praxis_receipt=receipt()), scopes=EXPLORER)
    assert caught.value.code == "unauthorized"
    assert rows(ledger) == []


def test_unverified_agent_work_lands_in_quarantine(ledger):
    result = commit(ledger, batch(namespace="quarantine:owner"))
    assert len(result["assertions"]) == 1 and "lineage_artifact_id" not in result
    assert rows(ledger) == [] and len(rows(ledger, "quarantine:owner")) == 1


def test_a_verified_receipt_promotes_into_the_owner_namespace_with_lineage(ledger):
    result = commit(ledger, batch(praxis_receipt=receipt()))
    stored = rows(ledger)
    assert [r["object_value"] for r in stored] == ["shipping"] and stored[0]["praxis_process_id"] == "praxis-p1"
    upstream = ArtifactGraph(ledger.conn, initialize=False).upstream(result["lineage_artifact_id"])
    sources = {edge.get("dependency_id") for edge in upstream["edges"]}
    assert {"praxis:praxis-p1", "noesis:doc/42#p3"} <= sources


@pytest.mark.parametrize("bad, code", [
    (lambda r: {**r, "signature": "0" * 64}, "praxis_receipt_signature_invalid"),
    (lambda r: receipt(assertions=[{**ASSERTIONS[0], "object_value": "cancelled"}]), "praxis_receipt_batch_mismatch"),
    (lambda r: receipt(process_id="praxis-other"), "praxis_receipt_process_mismatch"),
    (lambda r: receipt(key=b"attacker-key"), "praxis_receipt_signature_invalid"),
    (lambda r: {k: v for k, v in r.items() if k != "snapshot_digest"}, "invalid_praxis_receipt"),
])
def test_a_receipt_that_does_not_authorize_this_batch_fails_closed(ledger, bad, code):
    with pytest.raises(LedgerError) as caught:
        commit(ledger, batch(praxis_receipt=bad(receipt())))
    assert caught.value.code == code
    assert rows(ledger) == []


def test_without_a_configured_key_receipts_cannot_be_verified(monkeypatch):
    monkeypatch.delenv("NOESIS_PRAXIS_RECEIPT_KEY", raising=False)
    ledger = MemoryLedger(duckdb.connect(":memory:"))
    with pytest.raises(LedgerError) as caught:
        commit(ledger, batch(praxis_receipt=receipt()))
    assert caught.value.code == "praxis_receipt_key_unconfigured"


def test_people_and_operators_are_unaffected(ledger):
    person = {"knowledge:memory:read", "knowledge:memory:write", "namespace:owner:write"}
    commit(ledger, batch(process_id=None, batch_id="b2"), scopes=person)
    assert len(rows(ledger)) == 1
