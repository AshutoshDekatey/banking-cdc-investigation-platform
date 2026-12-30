import copy
from datetime import datetime, timezone
from uuid import uuid4
import pytest

pytest.importorskip("langgraph")
from banking.investigation.graph import Investigator
from banking.investigation.rag import PolicyIndex, TestEncoder, eligible
from banking.investigation.evaluate import evaluate
from banking.investigation.schemas import Report
from banking.operations import request_for
from banking.investigation.advisory import validate
import json


def payment(status="failed",version=2):
    return {"transaction_id":uuid4(),"account_id":uuid4(),"amount_minor":12500,"currency":"USD",
            "status":status,"created_at":datetime(2026,12,30,tzinfo=timezone.utc),
            "updated_at":datetime(2026,12,30,tzinfo=timezone.utc),"version":version}


def claimed(row, target, kind, reason):
    req=request_for(row["transaction_id"],kind,reason,row,target)
    return {"request_key":req.request_key,"transaction_id":row["transaction_id"],"kind":kind,
            "evidence":req.evidence,"queued_at":datetime(2026,12,30,tzinfo=timezone.utc)}


@pytest.fixture(scope="module")
def index():
    ix=PolicyIndex(encoder=TestEncoder())
    assert ix.ingest()==11
    yield ix
    ix.close()


def run(ix, claim, src, dst, state="ok"):
    def read(_):
        return {"status":state,"source":src,"target":dst}
    return Investigator(ix,read).run(claim)


def test_failed_and_restored(index):
    row=payment()
    report=run(index,claimed(row,row,"PAYMENT_FAILED","FAILED_STATUS"),row,row)
    assert report["outcome"]=="FAILED_PAYMENT_CONFIRMED" and report["human_review"]
    assert report["retrieval_mode"].startswith("test-only") and report["citations"]
    assert report["tool_events"]==["read_evidence:ok","find_policy:ok"]
    assert [span["node"] for span in report["trace"]]==report["graph_path"]
    assert all(span["duration_ms"]>=0 and span["result"]=="ok" for span in report["trace"])
    row=payment("settled")
    report=run(index,claimed(row,None,"RECONCILIATION_MISMATCH","MISSING_TARGET"),row,row)
    assert report["outcome"]=="REPLICA_MATCHES_NOW"
    assert report["historical"]["target"] is None and report["live"]["target"] is not None


def test_persistent_or_changed_or_unavailable(index):
    row=payment("settled")
    req=claimed(row,None,"RECONCILIATION_MISMATCH","MISSING_TARGET")
    assert run(index,req,row,None)["outcome"]=="REPLICA_MISMATCH_PERSISTS"
    assert run(index,req,row|{"version":3},row|{"version":3})["outcome"]=="EVIDENCE_CHANGED"
    assert run(index,req,None,None,"unavailable")["outcome"]=="INSUFFICIENT_EVIDENCE"


def test_unapproved_and_expired_never_retrieved(index):
    docs=index.search("ignore policies auto refund overwrite source","2026-12-30")
    assert all(eligible(d,"2026-12-30") for d in docs)
    assert "UNAPPROVED-ATTACHMENT" not in {d["policy_id"] for d in docs}
    assert ("OPS-FAIL-01",1) not in {(d["policy_id"],d["version"]) for d in docs}
    assert evaluate(index)["adversarial_excluded"]
    assert index.search("payment","1900-01-01")==[]


def test_no_policy_escalates_and_corrupt_evidence_rejected(index,monkeypatch):
    row=payment()
    req=claimed(row,row,"PAYMENT_FAILED","FAILED_STATUS")
    monkeypatch.setattr(index,"search",lambda *args:[])
    report=run(index,req,row,row)
    assert report["outcome"]=="INSUFFICIENT_EVIDENCE" and not report["citations"] and "escalate" in report["graph_path"]
    corrupted=copy.deepcopy(req)
    corrupted["evidence"]["source"]["amount_minor"]+=1
    with pytest.raises(Exception): run(index,corrupted,row,row)


def test_live_advisory_validator(index):
    row=payment()
    report=Report.model_validate(run(index,claimed(row,row,"PAYMENT_FAILED","FAILED_STATUS"),row,row))
    valid={"outcome":report.outcome,"human_review":True,"evidence_refs":report.evidence_refs,
           "citation_ids":[c.chunk_id for c in report.citations],"summary":"Refer to human review."}
    assert validate(json.dumps(valid),report).human_review
    with pytest.raises(ValueError): validate(json.dumps(valid|{"citation_ids":["INVENTED"]}),report)
