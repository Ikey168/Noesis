"""Praxis publication receipts for agent writes to the memory ledger (NOESIS-02).

An agent token (scope ``knowledge:memory:agent``) cannot write the owner's memory directly. Its
batch either carries a receipt that praxis.host signed after verification approved the run, or it
goes to a ``quarantine:<namespace>`` namespace pending verification.

A receipt is ``{process_id, attempt_id, contract_hash, snapshot_digest, assertions_digest,
issued_at_ms, signature}``. ``signature`` is HMAC-SHA256, keyed with the secret shared by
praxis.host and Noesis (``NOESIS_PRAXIS_RECEIPT_KEY``), over the canonical JSON of every other
field. ``assertions_digest`` is the SHA-256 of the canonical JSON of the batch's ``assertions``
array exactly as submitted, so a receipt authorizes one batch and nothing else.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any

AGENT_SCOPE = "knowledge:memory:agent"
QUARANTINE_PREFIX = "quarantine:"
FIELDS = ("process_id", "attempt_id", "contract_hash", "snapshot_digest", "assertions_digest", "issued_at_ms")


class ReceiptError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def assertions_digest(assertions: Any) -> str:
    return hashlib.sha256(canonical(assertions)).hexdigest()


def sign(receipt: Mapping[str, Any], key: bytes) -> str:
    return hmac.new(key, canonical({field: receipt[field] for field in FIELDS}), hashlib.sha256).hexdigest()


def verify(receipt: Any, batch: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """The verified receipt, or ``ReceiptError``. Fails closed when no key is configured."""
    if not key:
        raise ReceiptError("praxis_receipt_key_unconfigured")
    if not isinstance(receipt, Mapping) or set(receipt) != {*FIELDS, "signature"}:
        raise ReceiptError("invalid_praxis_receipt")
    if not all(isinstance(receipt[f], str) and receipt[f] for f in FIELDS if f != "issued_at_ms") \
            or isinstance(receipt["issued_at_ms"], bool) or not isinstance(receipt["issued_at_ms"], int):
        raise ReceiptError("invalid_praxis_receipt")
    if not isinstance(receipt["signature"], str) or not hmac.compare_digest(receipt["signature"], sign(receipt, key)):
        raise ReceiptError("praxis_receipt_signature_invalid")
    if receipt["process_id"] != batch.get("praxis_process_id"):
        raise ReceiptError("praxis_receipt_process_mismatch")
    if receipt["assertions_digest"] != assertions_digest(batch.get("assertions")):
        raise ReceiptError("praxis_receipt_batch_mismatch")
    return dict(receipt)
