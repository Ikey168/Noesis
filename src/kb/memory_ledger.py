"""noesis-memory-v2: a bi-temporal assertion ledger with preview-bound, atomic supersession.

Facts about people, projects and infrastructure change. Instead of overwriting rows, the ledger keeps
every assertion with two time axes:

* **valid time** (``valid_from_ms`` / ``valid_to_ms``): when the fact holds in the world;
* **recorded time** (``recorded_at_ms`` / ``superseded_at_ms``): when the ledger believed it.

A correction is a new assertion that names the one it ``supersedes``; the old row gets
``superseded_by`` and ``superseded_at_ms`` and is otherwise never touched, so ``as_of_ms`` replays
exactly what the ledger held at any moment. Writes follow the noesis-transactions discipline:
``preview`` returns an ``approval_hash`` bound to the namespace watermark and the plan, and
``commit`` applies that exact plan atomically, refusing a stale preview.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

CONTRACT = "noesis-memory-v2"
PREVIEW_CONTRACT = "noesis-memory-v2-preview"
RESULT_CONTRACT = "noesis-memory-v2-result"
READ_SCOPE = "knowledge:memory:read"
WRITE_SCOPE = "knowledge:memory:write"
MAX_ASSERTIONS = 100
_LOCK = threading.RLock()

_DDL = """
CREATE TABLE IF NOT EXISTS knowledge_memory_assertions (
  assertion_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, subject_entity TEXT NOT NULL,
  predicate TEXT NOT NULL, object_json TEXT NOT NULL, valid_from_ms BIGINT, valid_to_ms BIGINT,
  recorded_at_ms BIGINT NOT NULL, superseded_by TEXT, superseded_at_ms BIGINT,
  praxis_process_id TEXT, source_locator TEXT, batch_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_assertions_key
  ON knowledge_memory_assertions(namespace, subject_entity, predicate);
CREATE TABLE IF NOT EXISTS knowledge_memory_ledger_batches (
  batch_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
  request_hash TEXT NOT NULL, result_json TEXT NOT NULL, committed_at_ms BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge_memory_ledger_watermarks (
  namespace TEXT PRIMARY KEY, watermark BIGINT NOT NULL
);
"""


class LedgerError(RuntimeError):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.details = code, message, details

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            result["details"] = self.details
        return result


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _now() -> int:
    return int(time.time() * 1000)


def authorize(scopes: Iterable[str], required: str, namespace: str) -> None:
    granted = set(scopes)
    if "operator" in granted:
        return
    access = {f"namespace:{namespace}:read", f"namespace:{namespace}:write"}
    if required == WRITE_SCOPE:
        access = {f"namespace:{namespace}:write"}
    if required not in granted or not granted & access:
        raise LedgerError("unauthorized", "memory ledger scope is not authorized")


def _optional_ms(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LedgerError("invalid_assertion", f"{field} must be a non-negative integer (ms)")
    return value


def _overlap(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    start = max(a["valid_from_ms"] or 0, b["valid_from_ms"] or 0)
    ends = [x for x in (a["valid_to_ms"], b["valid_to_ms"]) if x is not None]
    return not ends or start < min(ends)


class MemoryLedger:
    def __init__(self, conn: Any, *, initialize: bool = True, receipt_key: bytes | None = None) -> None:
        self.conn = conn
        configured = os.environ.get("NOESIS_PRAXIS_RECEIPT_KEY", "")
        self.receipt_key = receipt_key if receipt_key is not None else (configured.encode() or None)
        if initialize:
            conn.execute(_DDL)

    # ----------------------------------------------------------------- validation and planning
    @staticmethod
    def _validate(envelope: Mapping[str, Any]) -> dict[str, Any]:
        namespace = envelope.get("namespace")
        batch_id, key = envelope.get("batch_id"), envelope.get("idempotency_key")
        assertions = envelope.get("assertions")
        if not isinstance(namespace, str) or not namespace.strip():
            raise LedgerError("invalid_batch", "namespace is required")
        if not isinstance(batch_id, str) or not batch_id or not isinstance(key, str) or not key:
            raise LedgerError("invalid_batch", "batch_id and idempotency_key are required")
        if not isinstance(assertions, list) or not 1 <= len(assertions) <= MAX_ASSERTIONS:
            raise LedgerError("invalid_batch", f"1..{MAX_ASSERTIONS} assertions are required")
        process = envelope.get("praxis_process_id")
        if process is not None and (not isinstance(process, str) or not process):
            raise LedgerError("invalid_batch", "praxis_process_id must be a non-empty string")
        normalized = []
        for item in assertions:
            if not isinstance(item, Mapping):
                raise LedgerError("invalid_assertion", "each assertion must be an object")
            subject, predicate = item.get("subject_entity"), item.get("predicate")
            if not isinstance(subject, str) or not subject.strip() or not isinstance(predicate, str) or not predicate.strip():
                raise LedgerError("invalid_assertion", "subject_entity and predicate are required")
            if "object_value" not in item:
                raise LedgerError("invalid_assertion", "object_value is required")
            valid_from = _optional_ms(item.get("valid_from_ms"), "valid_from_ms")
            valid_to = _optional_ms(item.get("valid_to_ms"), "valid_to_ms")
            if valid_from is not None and valid_to is not None and valid_to <= valid_from:
                raise LedgerError("invalid_assertion", "valid_to_ms must be after valid_from_ms")
            locator, supersedes = item.get("source_locator"), item.get("supersedes")
            if locator is not None and (not isinstance(locator, str) or not locator):
                raise LedgerError("invalid_assertion", "source_locator must be a non-empty string")
            if supersedes is not None and (not isinstance(supersedes, str) or not supersedes):
                raise LedgerError("invalid_assertion", "supersedes must name an assertion_id")
            normalized.append({"subject_entity": subject, "predicate": predicate, "object_value": item["object_value"],
                               "valid_from_ms": valid_from, "valid_to_ms": valid_to,
                               "source_locator": locator, "supersedes": supersedes})
        return {"namespace": namespace, "batch_id": batch_id, "idempotency_key": key,
                "praxis_process_id": process, "assertions": normalized,
                "praxis_receipt": envelope.get("praxis_receipt"), "raw_assertions": assertions}

    def watermark(self, namespace: str) -> int:
        row = self.conn.execute("SELECT watermark FROM knowledge_memory_ledger_watermarks WHERE namespace=?",
                                [namespace]).fetchone()
        return int(row[0]) if row else 0

    def _plan(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        new, supersessions, conflicts = [], [], []
        targets: set[str] = set()
        for index, item in enumerate(payload["assertions"]):
            assertion_id = "assertion:" + _digest({"batch": payload["batch_id"], "index": index, "item": item})[:24]
            new.append({"index": index, "assertion_id": assertion_id})
            target = item["supersedes"]
            if target is None:
                continue
            row = self.conn.execute("SELECT namespace, superseded_by FROM knowledge_memory_assertions "
                                    "WHERE assertion_id=?", [target]).fetchone()
            if row is None or row[0] != payload["namespace"]:
                conflicts.append({"index": index, "code": "supersedes_not_found", "assertion_id": target})
            elif row[1] is not None:
                conflicts.append({"index": index, "code": "supersedes_not_active", "assertion_id": target})
            elif target in targets:
                conflicts.append({"index": index, "code": "superseded_twice", "assertion_id": target})
            else:
                supersessions.append({"assertion_id": target, "superseded_by": assertion_id})
            targets.add(target)
        return {"new": new, "supersessions": supersessions, "conflicts": conflicts}

    # ----------------------------------------------------------------- writes
    def _gate(self, payload: Mapping[str, Any], scopes: Iterable[str]) -> dict[str, Any] | None:
        """Agent writes need a verified Praxis receipt, or a quarantine namespace (NOESIS-02)."""
        from src.kb.memory_receipts import (
            AGENT_SCOPE,
            QUARANTINE_PREFIX,
            ReceiptError,
            verify,
        )

        granted = set(scopes)
        if AGENT_SCOPE not in granted or "operator" in granted:
            return None
        if payload["praxis_receipt"] is None:
            if not payload["namespace"].startswith(QUARANTINE_PREFIX):
                raise LedgerError("praxis_receipt_required",
                                  "agent writes need a verified Praxis receipt or a quarantine namespace")
            return None
        try:
            return verify(payload["praxis_receipt"], {"praxis_process_id": payload["praxis_process_id"],
                                                      "assertions": payload["raw_assertions"]}, self.receipt_key)
        except ReceiptError as exc:
            raise LedgerError(exc.code, "the Praxis receipt does not authorize this batch") from None

    def preview(self, envelope: Mapping[str, Any], *, scopes: Iterable[str]) -> dict[str, Any]:
        payload = self._validate(envelope)
        authorize(scopes, WRITE_SCOPE, payload["namespace"])
        self._gate(payload, scopes)
        return self._preview(payload)

    def _preview(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        plan = self._plan(payload)
        base = self.watermark(payload["namespace"])
        return {"contract": PREVIEW_CONTRACT, "batch_id": payload["batch_id"], "namespace": payload["namespace"],
                "valid": not plan["conflicts"], "base_watermark": base,
                "approval_hash": _digest({"envelope": payload, "base_watermark": base, "plan": plan}), **plan}

    def commit(self, envelope: Mapping[str, Any], approval_hash: str, *, scopes: Iterable[str],
               recorded_at_ms: int | None = None) -> dict[str, Any]:
        payload = self._validate(envelope)
        authorize(scopes, WRITE_SCOPE, payload["namespace"])
        receipt = self._gate(payload, scopes)
        request_hash = _digest(payload)
        with _LOCK:
            prior = self.conn.execute("SELECT request_hash, result_json FROM knowledge_memory_ledger_batches "
                                      "WHERE idempotency_key=?", [payload["idempotency_key"]]).fetchone()
            if prior:
                if prior[0] != request_hash:
                    raise LedgerError("idempotency_conflict", "idempotency key was reused for a different batch")
                return json.loads(prior[1])
            if self.conn.execute("SELECT 1 FROM knowledge_memory_ledger_batches WHERE batch_id=?",
                                 [payload["batch_id"]]).fetchone():
                raise LedgerError("batch_id_reused", "batch_id is already committed")
            preview = self._preview(payload)
            if preview["approval_hash"] != approval_hash:
                raise LedgerError("stale_preview", "the ledger changed since the preview; preview again")
            if preview["conflicts"]:
                raise LedgerError("conflict", "the batch conflicts with the ledger", conflicts=preview["conflicts"])
            now = recorded_at_ms if recorded_at_ms is not None else _now()
            self.conn.execute("BEGIN")
            try:
                for entry, item in zip(preview["new"], payload["assertions"]):
                    self.conn.execute(
                        "INSERT INTO knowledge_memory_assertions VALUES (?,?,?,?,?,?,?,?,NULL,NULL,?,?,?)",
                        [entry["assertion_id"], payload["namespace"], item["subject_entity"], item["predicate"],
                         _canonical(item["object_value"]), item["valid_from_ms"], item["valid_to_ms"], now,
                         payload["praxis_process_id"], item["source_locator"], payload["batch_id"]])
                for change in preview["supersessions"]:
                    self.conn.execute("UPDATE knowledge_memory_assertions SET superseded_by=?, superseded_at_ms=? "
                                      "WHERE assertion_id=? AND superseded_by IS NULL",
                                      [change["superseded_by"], now, change["assertion_id"]])
                self.conn.execute("INSERT INTO knowledge_memory_ledger_watermarks VALUES (?,?) ON CONFLICT(namespace) "
                                  "DO UPDATE SET watermark=knowledge_memory_ledger_watermarks.watermark+1",
                                  [payload["namespace"], 1])
                result = {"contract": RESULT_CONTRACT, "batch_id": payload["batch_id"], "namespace": payload["namespace"],
                          "recorded_at_ms": now, "assertions": [e["assertion_id"] for e in preview["new"]],
                          "superseded": [c["assertion_id"] for c in preview["supersessions"]]}
                if receipt is not None:
                    result["lineage_artifact_id"] = self._lineage(payload, receipt, result, now)
                self.conn.execute("INSERT INTO knowledge_memory_ledger_batches VALUES (?,?,?,?,?,?)",
                                  [payload["batch_id"], payload["namespace"], payload["idempotency_key"], request_hash,
                                   _canonical(result), now])
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
        return result

    def _lineage(self, payload: Mapping[str, Any], receipt: Mapping[str, Any], result: Mapping[str, Any],
                 now: int) -> str:
        """Register the promoted batch in the local artifact graph that noesis-lineage reads."""
        from src.kb.artifacts import ArtifactGraph

        dependencies = [{"dependency_id": f"praxis:{receipt['process_id']}", "kind": "source",
                         "content_hash": receipt["snapshot_digest"],
                         "detail": {"attempt_id": receipt["attempt_id"], "contract_hash": receipt["contract_hash"]}}]
        dependencies += [{"dependency_id": locator, "kind": "source"}
                         for locator in sorted({a["source_locator"] for a in payload["assertions"] if a["source_locator"]})]
        artifact = ArtifactGraph(self.conn).register(
            payload["namespace"], "bundle", f"memory-batch:{payload['batch_id']}",
            {"assertions": result["assertions"], "superseded": result["superseded"]},
            configuration={"contract": CONTRACT, "receipt_signature": receipt["signature"]},
            producer={"name": "praxis.host", "version": "1"}, dependencies=dependencies, now_ms=now)
        return str(artifact["artifact_id"])

    # ----------------------------------------------------------------- reads
    @staticmethod
    def _row(row: tuple[Any, ...]) -> dict[str, Any]:
        return {"contract": CONTRACT, "assertion_id": row[0], "namespace": row[1], "subject_entity": row[2],
                "predicate": row[3], "object_value": json.loads(row[4]), "valid_from_ms": row[5],
                "valid_to_ms": row[6], "recorded_at_ms": int(row[7]), "superseded_by": row[8],
                "superseded_at_ms": row[9], "praxis_process_id": row[10], "source_locator": row[11]}

    def query(self, namespace: str, *, scopes: Iterable[str], subject_entity: str | None = None,
              predicate: str | None = None, as_of_ms: int | None = None, valid_at_ms: int | None = None,
              limit: int = 100) -> dict[str, Any]:
        """Active assertions (or, with ``as_of_ms``, those the ledger held then) plus contradictions."""
        authorize(scopes, READ_SCOPE, namespace)
        if not 1 <= limit <= 1000:
            raise LedgerError("invalid_query", "limit must be 1..1000")
        sql = ["SELECT * FROM knowledge_memory_assertions WHERE namespace=?"]
        args: list[Any] = [namespace]
        if as_of_ms is None:
            sql.append("AND superseded_by IS NULL")
        else:
            sql.append("AND recorded_at_ms <= ? AND (superseded_at_ms IS NULL OR superseded_at_ms > ?)")
            args += [as_of_ms, as_of_ms]
        if valid_at_ms is not None:
            sql.append("AND (valid_from_ms IS NULL OR valid_from_ms <= ?) AND (valid_to_ms IS NULL OR valid_to_ms > ?)")
            args += [valid_at_ms, valid_at_ms]
        for column, value in (("subject_entity", subject_entity), ("predicate", predicate)):
            if value is not None:
                sql.append(f"AND {column}=?")
                args.append(value)
        sql.append("ORDER BY subject_entity, predicate, recorded_at_ms, assertion_id LIMIT ?")
        args.append(limit)
        rows = [self._row(r) for r in self.conn.execute(" ".join(sql), args).fetchall()]
        contradictions = []
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if (a["subject_entity"], a["predicate"]) == (b["subject_entity"], b["predicate"]) \
                        and _canonical(a["object_value"]) != _canonical(b["object_value"]) and _overlap(a, b):
                    contradictions.append({"subject_entity": a["subject_entity"], "predicate": a["predicate"],
                                           "assertions": [a["assertion_id"], b["assertion_id"]]})
        return {"contract": CONTRACT, "namespace": namespace, "as_of_ms": as_of_ms, "valid_at_ms": valid_at_ms,
                "assertions": rows, "contradictions": contradictions}
