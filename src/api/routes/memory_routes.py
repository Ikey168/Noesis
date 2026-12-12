"""REST entry for praxis.host: commit a receipt-bearing batch into the memory ledger (NOESIS-02).

``POST /memory/assertions`` takes a noesis-memory-v2 batch with a ``praxis_receipt``. The caller must
be an API key holding ``memory:promote`` (or ``memory:promote:<namespace>``); the batch is then
previewed and committed through the ledger's agent gate, so it lands in the owner's namespace only if
the receipt verifies (``NOESIS_PRAXIS_RECEIPT_KEY``). Replays of the same batch are idempotent.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Request

router = APIRouter(prefix="/memory", tags=["memory"])

PROMOTE = "memory:promote"
STATUS = {"unauthorized": 403, "praxis_receipt_required": 422, "conflict": 409, "stale_preview": 409,
          "idempotency_conflict": 409, "batch_id_reused": 409}


def _connect():
    import duckdb

    from src.config.env import warehouse_path

    return duckdb.connect(warehouse_path())


@router.post("/assertions", status_code=201)
async def promote_assertions(request: Request, batch: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    from src.api.auth.key_permissions import api_key_permissions
    from src.kb.memory_ledger import READ_SCOPE, WRITE_SCOPE, LedgerError, MemoryLedger
    from src.kb.memory_receipts import AGENT_SCOPE

    namespace = batch.get("namespace")
    permissions = api_key_permissions(request)
    if permissions is None or not isinstance(namespace, str) or (
            PROMOTE not in permissions and f"{PROMOTE}:{namespace}" not in permissions):
        raise HTTPException(status_code=403, detail={"code": "memory_promote_denied",
                                                     "required": f"{PROMOTE}:{namespace}"})
    if "praxis_receipt" not in batch:
        raise HTTPException(status_code=422, detail={"code": "praxis_receipt_required"})
    scopes = {AGENT_SCOPE, READ_SCOPE, WRITE_SCOPE, f"namespace:{namespace}:write"}
    conn = _connect()
    try:
        ledger = MemoryLedger(conn)
        preview = ledger.preview(batch, scopes=scopes)
        return ledger.commit(batch, preview["approval_hash"], scopes=scopes)
    except LedgerError as exc:
        status = STATUS.get(exc.code, 403 if exc.code.startswith("praxis_receipt") else 422)
        raise HTTPException(status_code=status, detail=exc.as_dict()) from None
    finally:
        conn.close()
