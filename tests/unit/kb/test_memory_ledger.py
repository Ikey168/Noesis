"""noesis-memory-v2: bi-temporal assertions, preview-bound atomic supersession, as-of replay."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
from jsonschema import Draft7Validator

from src.kb.memory_ledger import CONTRACT, LedgerError, MemoryLedger

ROOT = Path(__file__).resolve().parents[3]
SCHEMA = json.loads((ROOT / "contracts/schemas/jsonschema/noesis-memory-v2.json").read_text())
WRITER = {"knowledge:memory:read", "knowledge:memory:write", "namespace:owner:write"}
READER = {"knowledge:memory:read", "namespace:owner:read"}


def batch(batch_id, *assertions, process=None):
    return {"namespace": "owner", "batch_id": batch_id, "idempotency_key": "key-" + batch_id,
            "assertions": list(assertions), "praxis_process_id": process}


def write(ledger, envelope, at):
    preview = ledger.preview(envelope, scopes=WRITER)
    return ledger.commit(envelope, preview["approval_hash"], scopes=WRITER, recorded_at_ms=at)


@pytest.fixture
def ledger():
    return MemoryLedger(duckdb.connect(":memory:"))


def test_supersession_closes_the_old_row_and_as_of_replays_prior_state(ledger):
    first = write(ledger, batch("b1", {"subject_entity": "project:modulo", "predicate": "priority",
                                       "object_value": "high", "source_locator": "noesis:note/1"},
                                process="praxis-p1"), at=1_000)
    old = first["assertions"][0]
    second = write(ledger, batch("b2", {"subject_entity": "project:modulo", "predicate": "priority",
                                        "object_value": "low", "supersedes": old}), at=2_000)
    current = ledger.query("owner", scopes=READER)
    assert [a["object_value"] for a in current["assertions"]] == ["low"]
    before = ledger.query("owner", scopes=READER, as_of_ms=1_500)
    assert [a["object_value"] for a in before["assertions"]] == ["high"]
    assert ledger.query("owner", scopes=READER, as_of_ms=1_500) == before                 # deterministic replay
    history = ledger.conn.execute("SELECT object_json, superseded_by, superseded_at_ms FROM knowledge_memory_assertions "
                                  "WHERE assertion_id=?", [old]).fetchone()
    assert history == ('"high"', second["assertions"][0], 2_000)                       # closed, content untouched
    assert before["assertions"][0]["praxis_process_id"] == "praxis-p1"


def test_defaults_return_active_assertions_with_contradiction_warnings(ledger):
    write(ledger, batch("b1", {"subject_entity": "host:pi", "predicate": "vlan", "object_value": 20},
                        {"subject_entity": "host:pi", "predicate": "vlan", "object_value": 30,
                         "valid_from_ms": 500}), at=1_000)
    result = ledger.query("owner", scopes=READER)
    assert len(result["assertions"]) == 2
    assert result["contradictions"][0]["subject_entity"] == "host:pi"
    # Disjoint valid intervals are history, not a contradiction.
    write(ledger, batch("b2", {"subject_entity": "host:nas", "predicate": "ip", "object_value": "a", "valid_to_ms": 100},
                        {"subject_entity": "host:nas", "predicate": "ip", "object_value": "b", "valid_from_ms": 100}),
          at=1_100)
    nas = ledger.query("owner", scopes=READER, subject_entity="host:nas")
    assert nas["contradictions"] == [] and len(nas["assertions"]) == 2
    assert [a["object_value"] for a in ledger.query("owner", scopes=READER, subject_entity="host:nas",
                                                    valid_at_ms=50)["assertions"]] == ["a"]


def test_a_stale_preview_and_conflicting_supersessions_are_refused(ledger):
    first = write(ledger, batch("b1", {"subject_entity": "s", "predicate": "p", "object_value": 1}), at=1)["assertions"][0]
    envelope = batch("b2", {"subject_entity": "s", "predicate": "p", "object_value": 2, "supersedes": first})
    preview = ledger.preview(envelope, scopes=WRITER)
    write(ledger, batch("b3", {"subject_entity": "x", "predicate": "p", "object_value": 0}), at=2)   # ledger moved
    with pytest.raises(LedgerError, match="preview again"):
        ledger.commit(envelope, preview["approval_hash"], scopes=WRITER)
    write(ledger, envelope, at=3)
    again = batch("b4", {"subject_entity": "s", "predicate": "p", "object_value": 3, "supersedes": first})
    preview = ledger.preview(again, scopes=WRITER)
    assert preview["valid"] is False and preview["conflicts"][0]["code"] == "supersedes_not_active"
    with pytest.raises(LedgerError) as caught:
        ledger.commit(again, preview["approval_hash"], scopes=WRITER)
    assert caught.value.code == "conflict"
    assert len(ledger.query("owner", scopes=READER, subject_entity="s")["assertions"]) == 1


def test_commits_are_idempotent_and_keys_cannot_be_reused(ledger):
    envelope = batch("b1", {"subject_entity": "s", "predicate": "p", "object_value": 1})
    first = write(ledger, envelope, at=1)
    assert write(ledger, envelope, at=99) == first
    changed = {**envelope, "assertions": [{"subject_entity": "s", "predicate": "p", "object_value": 2}]}
    with pytest.raises(LedgerError) as caught:
        write(ledger, changed, at=2)
    assert caught.value.code == "idempotency_conflict"


def test_scopes_are_enforced(ledger):
    with pytest.raises(LedgerError, match="not authorized"):
        ledger.preview(batch("b1", {"subject_entity": "s", "predicate": "p", "object_value": 1}), scopes=READER)
    with pytest.raises(LedgerError, match="not authorized"):
        ledger.query("owner", scopes={"knowledge:memory:read", "namespace:other:read"})


def test_assertions_conform_to_the_versioned_contract(ledger):
    Draft7Validator.check_schema(SCHEMA)
    first = write(ledger, batch("b1", {"subject_entity": "s", "predicate": "p", "object_value": {"k": [1, 2]},
                                       "valid_from_ms": 10, "valid_to_ms": 20, "source_locator": "noesis:doc/1"},
                                process="praxis-1"), at=5)["assertions"][0]
    write(ledger, batch("b2", {"subject_entity": "s", "predicate": "p", "object_value": None, "supersedes": first}), at=6)
    rows = ledger.query("owner", scopes=READER, as_of_ms=5)["assertions"] + ledger.query("owner", scopes=READER)["assertions"]
    for row in rows:
        assert row["contract"] == CONTRACT
        assert list(Draft7Validator(SCHEMA).iter_errors(row)) == []
