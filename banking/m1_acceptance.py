"""Read-only snapshots and acceptance report for the isolated M1 integration drill."""
import argparse
import hashlib
import json
from collections import Counter


EXPECTED_COUNTS = {"source_active": 148, "target_active": 148, "target_deleted": 12,
                   "poison_records": 1}


def fingerprint(value):
    encoded = json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def validate_snapshot(report):
    for key, expected in EXPECTED_COUNTS.items():
        if report.get(key) != expected:
            raise ValueError(f"{key}: expected {expected}, got {report.get(key)}")
    if report.get("source_matches_target") is not True:
        raise ValueError("Active source and target rows differ")
    receipts = report.get("receipt_counts", {})
    if (receipts.get("accepted", 0) <= 0 or receipts.get("tombstone") != 12
            or receipts.get("quarantined") != 1):
        raise ValueError(f"Unexpected receipt outcomes: {receipts}")
    digest = report.get("fingerprint")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Missing or invalid SHA-256 fingerprint")


def snapshot():
    # Imported here so report-validation tests need only the standard library.
    import psycopg
    from banking.config import dsn
    from banking.reconcile import COLUMNS

    with psycopg.connect(dsn("source")) as source, psycopg.connect(dsn("target")) as target:
        for conn in (source, target):
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        source_rows = source.execute(
            f"SELECT {COLUMNS} FROM bank.transactions ORDER BY transaction_id"
        ).fetchall()
        target_rows = target.execute(
            f"SELECT {COLUMNS}, deleted FROM ingest.transaction_state ORDER BY transaction_id"
        ).fetchall()
        receipts = target.execute(
            "SELECT topic, partition_id, offset_id, outcome FROM ingest.receipts "
            "ORDER BY topic, partition_id, offset_id"
        ).fetchall()
        quarantine = target.execute(
            "SELECT topic, partition_id, offset_id, raw_key, raw_value, reason, received_at "
            "FROM ingest.quarantine ORDER BY topic, partition_id, offset_id"
        ).fetchall()
    active = [row[:-1] for row in target_rows if not row[-1]]
    result = {
        "source_active": len(source_rows),
        "target_active": len(active),
        "target_deleted": sum(bool(row[-1]) for row in target_rows),
        "source_matches_target": source_rows == active,
        "poison_records": sum(row[4] == b"invalid-json" for row in quarantine),
        "receipt_counts": dict(Counter(row[-1] for row in receipts)),
        "fingerprint": fingerprint([source_rows, target_rows, receipts, quarantine]),
    }
    validate_snapshot(result)
    return result


def acceptance(before, replay, repaired):
    for item in (before, replay, repaired):
        validate_snapshot(item)
    if before != replay:
        raise ValueError("Replay changed source/target state, CDC receipts or quarantine")
    if before != repaired:
        raise ValueError("Backfill failed to restore the pre-repair state")
    return {"status": "PASS", "checks": {
        "source_matches_target": True,
        "replay_unchanged": True,
        "backfill_restored": True,
    }, "snapshot": repaired}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["snapshot", "report"])
    parser.add_argument("snapshots", nargs="*")
    args = parser.parse_args()
    if args.mode == "snapshot":
        if args.snapshots:
            parser.error("snapshot takes no JSON arguments")
        print(json.dumps(snapshot(), sort_keys=True))
    else:
        if len(args.snapshots) != 3:
            parser.error("report requires before, replay and repaired JSON snapshots")
        result = acceptance(*(json.loads(value) for value in args.snapshots))
        print("M1_ACCEPTANCE=" + json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
