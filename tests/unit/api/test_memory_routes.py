"""POST /memory/assertions: praxis.host promotes receipt-bearing batches into the memory ledger."""

from __future__ import annotations

import duckdb
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.api.routes import memory_routes
from src.kb.memory_ledger import MemoryLedger
from src.kb.memory_receipts import assertions_digest, sign

KEY = "shared-praxis-noesis-receipt-key"
KEY_BYTES = KEY.encode()
ASSERTIONS = [{"subject_entity": "project:modulo", "predicate": "status", "object_value": "shipping",
               "source_locator": "noesis:doc/42#p3"}]


def receipt(assertions=ASSERTIONS, key=KEY_BYTES):
    body = {"process_id": "praxis-p1", "attempt_id": "a1", "contract_hash": "c" * 64, "snapshot_digest": "s" * 64,
            "assertions_digest": assertions_digest(assertions), "issued_at_ms": 1_000}
    return {**body, "signature": sign(body, key)}


def batch(**change):
    return {"namespace": "owner", "batch_id": "praxis-b1", "idempotency_key": "praxis-b1",
            "praxis_process_id": "praxis-p1", "assertions": ASSERTIONS, "praxis_receipt": receipt(), **change}


@pytest.fixture
def client(tmp_path, monkeypatch):
    warehouse = tmp_path / "warehouse.duckdb"
    monkeypatch.setattr(memory_routes, "_connect", lambda: duckdb.connect(str(warehouse)))
    monkeypatch.setenv("NOESIS_PRAXIS_RECEIPT_KEY", KEY)
    app = FastAPI()
    permissions = {"value": ["memory:promote:owner"]}

    @app.middleware("http")
    async def api_key(request: Request, call_next):
        if permissions["value"] is not None:  # what the API-key authentication middleware sets
            request.state.api_key_auth = True
            request.state.api_key_permissions = permissions["value"]
        return await call_next(request)
    app.include_router(memory_routes.router)
    test_client = TestClient(app)
    test_client.permissions = permissions
    test_client.warehouse = warehouse
    return test_client


def stored(client):
    conn = duckdb.connect(str(client.warehouse))
    try:
        return MemoryLedger(conn).query("owner", scopes={"operator"})["assertions"]
    finally:
        conn.close()


def test_a_verified_batch_is_committed_and_replays_are_idempotent(client):
    first = client.post("/memory/assertions", json=batch())
    assert first.status_code == 201, first.text
    assert client.post("/memory/assertions", json=batch()).json() == first.json()
    rows = stored(client)
    assert [r["object_value"] for r in rows] == ["shipping"] and rows[0]["praxis_process_id"] == "praxis-p1"
    assert first.json()["lineage_artifact_id"].startswith("artifact:")


@pytest.mark.parametrize("permissions, body, status, code", [
    (None, batch(), 403, "memory_promote_denied"),                                  # not an API key
    (["documents:ingest"], batch(), 403, "memory_promote_denied"),                  # wrong permission
    (["memory:promote:other"], batch(), 403, "memory_promote_denied"),              # other namespace
    (["memory:promote"], {k: v for k, v in batch().items() if k != "praxis_receipt"}, 422, "praxis_receipt_required"),
    (["memory:promote"], batch(praxis_receipt={**receipt(), "signature": "0" * 64}), 403,
     "praxis_receipt_signature_invalid"),
    (["memory:promote"], batch(praxis_receipt=receipt(assertions=[{**ASSERTIONS[0], "object_value": "x"}])), 403,
     "praxis_receipt_batch_mismatch"),
])
def test_anything_short_of_a_verified_receipt_is_refused(client, permissions, body, status, code):
    client.permissions["value"] = permissions
    response = client.post("/memory/assertions", json=body)
    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code
    client.permissions["value"] = ["memory:promote:owner"]
    assert stored(client) == []
