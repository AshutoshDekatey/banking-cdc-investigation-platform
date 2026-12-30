import copy
import pytest
from banking.m2_acceptance import acceptance


def stages():
    ids = [f"failed-{i}" for i in range(9)]
    queue = [{"key": x, "kind": "PAYMENT_FAILED", "transaction_id": x,
              "reason": "FAILED_STATUS", "fingerprint": "row-" + x} for x in ids]
    missing = "missing-1"
    added = {"key": "new", "kind": "RECONCILIATION_MISMATCH",
             "transaction_id": missing, "reason": "MISSING_TARGET", "fingerprint": "original"}
    result = []
    for i in range(5):
        fault = i in (1, 2)
        result.append({"audit": {"run_id": i+1, "exception_count": int(fault)},
                       "source_active": 27, "target_active": 27-int(fault), "target_deleted": 3,
                       "mismatch_ids": [missing] if fault else [], "failed_source_ids": ids[:],
                       "state_fingerprint": "fault" if fault else "healthy",
                       "queue": copy.deepcopy(queue if i == 0 else queue + [added])})
    return missing, result


def test_m2_gate_accepts_exact_repair_and_immutable_queue():
    missing, events = stages()
    assert acceptance(missing, *events)["status"] == "PASS"


@pytest.mark.parametrize("mutation", ["duplicate", "overwritten", "wrong_repair", "audit_missing"])
def test_m2_gate_rejects_subtle_regressions(mutation):
    missing, events = stages()
    if mutation == "duplicate":
        events[2]["queue"].append(events[2]["queue"][0])
    elif mutation == "overwritten":
        events[3]["queue"][-1]["fingerprint"] = "new metadata"
    elif mutation == "wrong_repair":
        events[4]["state_fingerprint"] = "different"
    else:
        events[2]["audit"]["run_id"] = events[1]["audit"]["run_id"]
    with pytest.raises(AssertionError):
        acceptance(missing, *events)
