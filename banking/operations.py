"""Immutable, version-aware investigation requests for M2.

No AI calls or payment mutations. The caller owns the target transaction.
"""
import hashlib
import json
from dataclasses import dataclass

from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class InvestigationRequest:
    request_key: str
    transaction_id: str
    kind: str
    evidence: dict


def canonical(value) -> str:
    # Connections use UTC. UUIDs and timestamps are encoded consistently.
    return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))


def request_for(transaction_id, kind, reason, source, target):
    evidence = json.loads(canonical({
        "schema_version": 1,
        "transaction_id": str(transaction_id),
        "kind": kind,
        "reason": reason,
        "source": source,
        "target": target,
    }))
    key = hashlib.sha256(canonical(evidence).encode()).hexdigest()
    return InvestigationRequest(key, str(transaction_id), kind, evidence)


def plan_requests(source_rows, target_rows):
    """Only matching failed rows are classified as payment failures.

    A mismatch wins when evidence disagrees, rather than inferring a financial
    failure from an incomplete replica. Identical evidence yields the same key.
    """
    requests = []
    for key in sorted(source_rows.keys() | target_rows.keys()):
        source, target = source_rows.get(key), target_rows.get(key)
        if source != target:
            reason = ("MISSING_TARGET" if target is None else
                      "TARGET_ONLY" if source is None else "ROW_MISMATCH")
            requests.append(request_for(key, "RECONCILIATION_MISMATCH", reason, source, target))
        elif source is not None and source["status"] == "failed":
            requests.append(request_for(key, "PAYMENT_FAILED", "FAILED_STATUS", source, target))
    return requests


def enqueue_requests(conn, run_id, requests):
    """Insert once per exact evidence key, preserving original request metadata."""
    inserted = 0
    for request in requests:
        inserted += conn.execute("""
            INSERT INTO ops.investigation_requests
                (request_key, transaction_id, kind, evidence, first_run_id)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (request_key) DO NOTHING
        """, (request.request_key, request.transaction_id, request.kind,
              Jsonb(request.evidence), run_id)).rowcount
    return inserted
