from copy import deepcopy
from uuid import uuid4

from banking.operations import plan_requests


def row(key, status="failed", version=2):
    return {"transaction_id": key, "status": status, "version": version,
            "amount_minor": 12345, "currency": "USD"}


def test_failed_payment_requires_matching_evidence():
    key = uuid4()
    failed = row(key)
    request, = plan_requests({key: failed}, {key: deepcopy(failed)})
    assert request.kind == "PAYMENT_FAILED"
    assert request.evidence["reason"] == "FAILED_STATUS"
    assert request.evidence["source"] == request.evidence["target"]
    assert plan_requests({key: row(key, "settled")}, {key: row(key, "settled")}) == []


def test_mismatch_has_priority_and_all_three_reasons():
    missing, extra, different = sorted([uuid4(), uuid4(), uuid4()])
    plans = plan_requests({missing: row(missing), different: row(different)},
                          {extra: row(extra), different: row(different, version=1)})
    assert {p.evidence["reason"] for p in plans} == {"MISSING_TARGET", "TARGET_ONLY", "ROW_MISMATCH"}
    assert {p.kind for p in plans} == {"RECONCILIATION_MISMATCH"}
    assert next(p for p in plans if p.evidence["reason"] == "MISSING_TARGET").evidence["target"] is None


def test_keys_ignore_mapping_order_but_distinguish_evidence_changes():
    key = uuid4()
    original = row(key)
    reordered = dict(reversed(list(original.items())))
    first, = plan_requests({key: original}, {key: original})
    again, = plan_requests({key: reordered}, {key: reordered})
    changed, = plan_requests({key: row(key, version=3)}, {key: row(key, version=3)})
    mismatch, = plan_requests({key: original}, {})
    assert first.request_key == again.request_key
    assert len(first.request_key) == 64
    assert len({first.request_key, changed.request_key, mismatch.request_key}) == 3
