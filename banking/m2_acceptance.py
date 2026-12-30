"""Read-only exact-state and investigation-queue acceptance for the M2 drill."""
import argparse
import json

import psycopg
from psycopg.rows import dict_row

from banking.config import dsn
from banking.m1_acceptance import fingerprint
from banking.operations import plan_requests
from banking.reconcile import COLUMNS


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def snapshot():
    with psycopg.connect(dsn("source"), row_factory=dict_row) as source, \
            psycopg.connect(dsn("target"), row_factory=dict_row) as target:
        for conn in (source, target):
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        src = source.execute(f"SELECT {COLUMNS} FROM bank.transactions ORDER BY transaction_id").fetchall()
        replica = target.execute(
            f"SELECT {COLUMNS}, deleted FROM ingest.transaction_state ORDER BY transaction_id"
        ).fetchall()
        receipts = target.execute("SELECT * FROM ingest.receipts ORDER BY topic, partition_id, offset_id").fetchall()
        poison = target.execute("SELECT * FROM ingest.quarantine ORDER BY topic, partition_id, offset_id").fetchall()
        audit = target.execute("""
            SELECT run_id, source_count, target_count, exception_count
            FROM ingest.reconciliation_runs ORDER BY run_id DESC LIMIT 1
        """).fetchone()
        exceptions = target.execute("""
            SELECT transaction_id FROM ingest.reconciliation_exceptions ORDER BY transaction_id
        """).fetchall()
        queue = target.execute("""
            SELECT * FROM ops.investigation_requests ORDER BY request_key
        """).fetchall()

    source_rows = {r["transaction_id"]: r for r in src}
    active = {r["transaction_id"]: {k: v for k, v in r.items() if k != "deleted"}
              for r in replica if not r["deleted"]}
    mismatch_ids = sorted(str(k) for k in source_rows.keys() | active.keys()
                          if source_rows.get(k) != active.get(k))
    require([str(row["transaction_id"]) for row in exceptions] == mismatch_ids,
            "Persisted mismatch IDs do not match actual source/replica discrepancy")
    require(audit is not None and (audit["source_count"], audit["target_count"], audit["exception_count"])
            == (len(src), len(active), len(mismatch_ids)), "Latest reconciliation audit does not match actual state")

    # The queue must include exact evidence for every currently observed issue.
    queued_by_key = {r["request_key"]: r for r in queue}
    for request in plan_requests(source_rows, active):
        row = queued_by_key.get(request.request_key)
        require(row is not None and row["evidence"] == request.evidence
                and row["kind"] == request.kind and str(row["transaction_id"]) == request.transaction_id,
                f"Missing or inconsistent evidence for {request.request_key}")
    require(all(r["state"] == "PENDING" for r in queue), "M2 must not execute or close investigations")
    return {
        "audit": audit,
        "source_active": len(src), "target_active": len(active),
        "target_deleted": sum(r["deleted"] for r in replica),
        "mismatch_ids": mismatch_ids,
        "failed_source_ids": sorted(str(k) for k, r in source_rows.items() if r["status"] == "failed"),
        "state_fingerprint": fingerprint([src, replica, receipts, poison]),
        "queue": [
            {"key": r["request_key"], "kind": r["kind"], "transaction_id": str(r["transaction_id"]),
             "reason": r["evidence"]["reason"], "fingerprint": fingerprint(r)}
            for r in queue
        ],
    }


def queue_fingerprints(stage):
    return {r["key"]: r["fingerprint"] for r in stage["queue"]}


def acceptance(missing_id, baseline, fault, repeat, repaired, final):
    stages = (baseline, fault, repeat, repaired, final)
    for i, stage in enumerate(stages):
        require(stage["source_active"] == 27 and stage["target_deleted"] == 3,
                "Unexpected workload counts")
        expected_mismatches = [missing_id] if i in (1, 2) else []
        require(stage["mismatch_ids"] == expected_mismatches, "Unexpected mismatch IDs")
        require(stage["target_active"] == 27 - len(expected_mismatches), "Unexpected active target count")
        require(len(stage["failed_source_ids"]) == 9 and stage["failed_source_ids"] == baseline["failed_source_ids"],
                "Unexpected failed-payment set")
        expected_queue_count = 9 if i == 0 else 10
        require(len(stage["queue"]) == len(queue_fingerprints(stage)) == expected_queue_count,
                "Missing or duplicate investigation requests")
        require(stage["audit"]["exception_count"] == len(expected_mismatches), "Unexpected audit count")
    require(all(a["audit"]["run_id"] < b["audit"]["run_id"] for a, b in zip(stages, stages[1:])),
            "Expected a new committed reconciliation audit per run")
    failed = [r for r in baseline["queue"] if r["kind"] == "PAYMENT_FAILED"]
    require(len(failed) == 9 and all(r["reason"] == "FAILED_STATUS" for r in failed)
            and sorted(r["transaction_id"] for r in failed) == baseline["failed_source_ids"],
            "Baseline requests do not match actual failed payments")
    base_keys = queue_fingerprints(baseline)
    fault_keys = queue_fingerprints(fault)
    require(all(fault_keys.get(k) == v for k, v in base_keys.items()),
            "Existing failed-payment requests were changed")
    new = [r for r in fault["queue"] if r["key"] not in base_keys]
    require(len(new) == 1 and new[0]["kind"] == "RECONCILIATION_MISMATCH"
            and new[0]["reason"] == "MISSING_TARGET" and new[0]["transaction_id"] == missing_id,
            "Incorrect or duplicate missing-replica request")
    require(all(queue_fingerprints(s) == fault_keys for s in (repeat, repaired, final)),
            "Repeated reconciliation or backfill modified the durable queue")
    require(fault["state_fingerprint"] == repeat["state_fingerprint"]
            and baseline["state_fingerprint"] != fault["state_fingerprint"],
            "Fault/repeat snapshots did not prove an actual, unchanged mismatch")
    require(baseline["state_fingerprint"] == repaired["state_fingerprint"] == final["state_fingerprint"],
            "Repair failed to reproduce exact initial replica and CDC receipts")
    return {"status": "PASS", "checks": {
        "failed_payment_requests": 9, "mismatch_requests": 1, "duplicate_requests": 0,
        "mismatch_detected": True, "repeated_trigger_unchanged": True,
        "repair_restored_exact_state": True, "investigation_history_preserved": True,
    }, "source_active": final["source_active"], "target_active": final["target_active"],
        "target_deleted": final["target_deleted"], "pending_requests": len(final["queue"]),
        "missing_transaction_id": missing_id, "audit_run_ids": [s["audit"]["run_id"] for s in stages],
        "state_fingerprint": final["state_fingerprint"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["snapshot", "report"])
    parser.add_argument("args", nargs="*")
    options = parser.parse_args()
    if options.mode == "snapshot":
        if options.args:
            parser.error("snapshot takes no arguments")
        print(json.dumps(snapshot(), sort_keys=True, default=str))
    else:
        if len(options.args) != 6:
            parser.error("report requires missing ID and five JSON snapshots")
        result = acceptance(options.args[0], *(json.loads(x) for x in options.args[1:]))
        print("M2_ACCEPTANCE=" + json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
