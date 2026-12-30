"""M3 exact-state, durable case and read-only API gate for the isolated drill."""
import argparse
from collections import Counter
import json
from urllib.request import urlopen
from urllib.error import HTTPError

import psycopg
from psycopg.rows import dict_row

from banking.config import dsn
from banking.investigation.graph import RULES
from banking.investigation.rag import LearnedEncoder, TestEncoder, eligible, load_policies
from banking.investigation.schemas import History, Report
from banking.m1_acceptance import fingerprint
from banking.reconcile import COLUMNS


def require(ok,message):
    if not ok: raise AssertionError(message)


def snapshot(allow_reclaim=False):
    with psycopg.connect(dsn("source"), row_factory=dict_row) as source, psycopg.connect(dsn("target"), row_factory=dict_row) as target:
        for conn in (source,target):
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        src=source.execute(f"SELECT {COLUMNS} FROM bank.transactions ORDER BY transaction_id").fetchall()
        dst=target.execute(f"SELECT {COLUMNS},deleted FROM ingest.transaction_state ORDER BY transaction_id").fetchall()
        receipts=target.execute("SELECT * FROM ingest.receipts ORDER BY topic,partition_id,offset_id").fetchall()
        poison=target.execute("SELECT * FROM ingest.quarantine ORDER BY topic,partition_id,offset_id").fetchall()
        requests=target.execute("SELECT * FROM ops.investigation_requests ORDER BY request_key").fetchall()
        cases=target.execute("SELECT * FROM ops.investigation_cases ORDER BY request_key").fetchall()
    active=[{k:v for k,v in row.items() if k!="deleted"} for row in dst if not row["deleted"]]
    require(src==active,"Source and replica no longer match")
    by_id={str(r["transaction_id"]):r for r in src}
    by_key={r["request_key"]:r for r in requests}
    policies={d["chunk_id"]:d for d in load_policies()}
    kinds=Counter()
    modes=set()
    ids=[]
    for row in cases:
        report=Report.model_validate(row["report"])
        q=by_key[report.request_key]
        require(q["state"]=="REVIEW_REQUIRED" and q["attempts"] in ((1,2) if allow_reclaim else (1,)) and q["lease_token"] is None,
                "Case has invalid request transition or retry count")
        require(report.historical==History.model_validate(q["evidence"]) and row["case_id"]==report.case_id,
                "Case does not preserve original evidence")
        # The drill has no ongoing source writes after reconciliation.
        from banking.investigation.schemas import Payment
        live=Payment.model_validate(by_id[str(report.transaction_id)])
        require(report.live.source==report.live.target==live and report.live.status=="ok","Incorrect live evidence")
        require(report.human_review and report.recommendation==RULES[report.outcome][1],
                "Unexpected recommendation or financial action")
        expected="FAILED_PAYMENT_CONFIRMED" if q["kind"]=="PAYMENT_FAILED" else "REPLICA_MATCHES_NOW"
        require(report.outcome==expected and report.citations,"Unexpected outcome or missing applicable policy")
        for c in report.citations:
            doc=policies.get(c.chunk_id)
            require(doc is not None and eligible(doc,report.as_of) and doc["topic"]==RULES[report.outcome][0]
                    and c.quote==doc["text"] and c.policy_id==doc["policy_id"] and c.version==doc["version"]
                    and c.chunk_id in report.retrieved_chunk_ids,"Fabricated or ineligible citation")
        require(report.tool_events==["read_evidence:ok","find_policy:ok"] and "grounded" in report.graph_path,
                "Required graph/tool path not executed")
        kinds[report.outcome]+=1
        modes.add(report.retrieval_mode)
        ids.append(str(report.case_id))
    return {
        "state_fingerprint":fingerprint([src,dst,receipts,poison]),
        "history_fingerprint":fingerprint([{k:r[k] for k in ("request_key","transaction_id","kind","evidence","first_run_id","queued_at")} for r in requests]),
        "queue_fingerprint":fingerprint(requests),
        "cases_fingerprint":fingerprint(cases),
        "source_active":len(src),"target_active":len(active),"target_deleted":sum(r["deleted"] for r in dst),
        "request_count":len(requests),"queue_states":dict(Counter(r["state"] for r in requests)),
        "case_count":len(cases),"outcomes":dict(kinds),"retrieval_modes":sorted(modes),"case_ids":ids,
    }


def smoke_api(url):
    def get(path):
        with urlopen(url.rstrip("/")+path,timeout=10) as response:
            return json.load(response)
    require(get("/health")=={"status":"ok"},"Case API health failed")
    rows=get("/cases")
    require(len(rows)==10 and all(get("/cases/"+r["case_id"])==r for r in rows),"Case API list/detail mismatch")
    try:
        get("/cases/00000000-0000-0000-0000-000000000000")
    except HTTPError as e:
        require(e.code==404,"Unexpected missing case response")
    else:
        raise AssertionError("Unknown case returned success")
    paths=get("/openapi.json")["paths"]
    require(all(set(methods)=={"get"} for methods in paths.values()),"Unexpected write API")
    return {"cases":len(rows),"read_only":True,"ids":sorted(r["case_id"] for r in rows)}


def acceptance(before,after,repeated,retrieval,api):
    require(before["source_active"]==before["target_active"]==27 and before["target_deleted"]==3,"Wrong workload")
    require(before["request_count"]==10 and before["case_count"]==0 and before["queue_states"]=={"PENDING":10},"Invalid starting queue")
    require(after["case_count"]==10 and after["request_count"]==10 and after["queue_states"]=={"REVIEW_REQUIRED":10},"Missing/duplicate/non-review case")
    require(after["outcomes"]=={"FAILED_PAYMENT_CONFIRMED":9,"REPLICA_MATCHES_NOW":1},"Wrong outcomes")
    require(before["state_fingerprint"]==after["state_fingerprint"]==repeated["state_fingerprint"],"Agent mutated payment/CDC data")
    require(before["history_fingerprint"]==after["history_fingerprint"]==repeated["history_fingerprint"],"Historical request changed")
    require(after==repeated,"Repeated trigger changed queue or cases")
    require(retrieval["cases"]==8 and retrieval["hits_at_4"]>=7 and retrieval["adversarial_excluded"],"Retrieval gate failed")
    require(after["retrieval_modes"]==[retrieval["retrieval_mode"]],"Encoder mismatch")
    require(api["cases"]==10 and api["read_only"] and api["ids"]==sorted(after["case_ids"]),"API failed")
    require(retrieval["retrieval_mode"] in (LearnedEncoder.name,TestEncoder.name),"Unknown embedding identity")
    learned=retrieval["retrieval_mode"]==LearnedEncoder.name
    return {"status":"PASS" if learned else "PASS_TEST_EMBEDDINGS",
            "checks":{"failed_payment_cases":9,"repaired_replica_cases":1,"duplicate_cases":0,
                      "review_required":10,"historical_evidence_unchanged":True,"payments_and_cdc_unchanged":True,
                      "citations_verified":True,"repeated_trigger_unchanged":True,"read_only_api_verified":True,
                      "adversarial_policy_excluded":True},
            "retrieval":{"mode":retrieval["retrieval_mode"],"hits_at_4":retrieval["hits_at_4"],
                         "cases":retrieval["cases"],"mrr_at_4":retrieval["mrr_at_4"]},
            "state_fingerprint":after["state_fingerprint"],"case_count":after["case_count"],
            "live_llm_calls":0}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("mode",choices=["snapshot","api","report"])
    parser.add_argument("args",nargs="*")
    a=parser.parse_args()
    if a.mode=="snapshot":
        print(json.dumps(snapshot(),sort_keys=True))
    elif a.mode=="api":
        print(json.dumps(smoke_api(a.args[0]),sort_keys=True))
    else:
        if len(a.args)!=5: parser.error("report requires before/after/repeated/retrieval/API JSON")
        print("M3_ACCEPTANCE="+json.dumps(acceptance(*(json.loads(v) for v in a.args)),sort_keys=True))


if __name__=="__main__":
    main()
