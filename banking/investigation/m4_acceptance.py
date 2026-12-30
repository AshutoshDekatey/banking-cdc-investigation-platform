"""M4 acceptance: prove real recovery, durable graph traces and live monitoring."""
import argparse
import base64
import json
import os
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import psycopg
from psycopg.rows import dict_row
from prometheus_client.parser import text_string_to_metric_families

from banking.config import dsn
from banking.investigation.acceptance import acceptance, require, snapshot
from banking.investigation.schemas import Report

PROMETHEUS = "http://prometheus:9090"
GRAFANA = "http://grafana:3000"
DASHBOARD_UID = "banking-operations"
DATASOURCE_UID = "banking-prometheus"
NODES = ("intake", "read_evidence", "assess", "retrieve_policy", "grounded", "report")


def json_get(url, auth=None):
    request = Request(url, headers={"Authorization":auth} if auth else {})
    with urlopen(request,timeout=8) as response:
        return json.load(response)


def eventually(fn, timeout=90):
    deadline=time.monotonic()+timeout
    while True:
        try:
            return fn()
        except (OSError,ValueError,AssertionError,KeyError) as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Monitoring gate timed out: {exc}") from exc
            time.sleep(2)


def scalar(expr, url=PROMETHEUS, auth=None):
    payload=json_get(url.rstrip("/")+"/api/v1/query?"+urlencode({"query":expr}),auth)
    require(payload["status"]=="success","Prometheus query failed")
    rows=payload["data"]["result"]
    require(len(rows)==1,f"Expected one series for {expr}, got {len(rows)}")
    return float(rows[0]["value"][1])


def expect_metrics(expected, url=PROMETHEUS, auth=None):
    actual={query:scalar(query,url,auth) for query in expected}
    for query,value in expected.items():
        require(actual[query]==value,f"{query}: expected {value}, got {actual[query]}")
    return actual


def recovery_record(crashed_key):
    with psycopg.connect(dsn("target"),row_factory=dict_row) as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        requests=c.execute("SELECT request_key,attempts,state,lease_token,lease_until FROM ops.investigation_requests ORDER BY request_key").fetchall()
        cases=c.execute("SELECT request_key,report FROM ops.investigation_cases ORDER BY request_key").fetchall()
    require(len(requests)==len(cases)==10,"Expected precisely ten requests and cases")
    require(all(q["state"]=="REVIEW_REQUIRED" and q["lease_token"] is None and q["lease_until"] is None for q in requests),"Unfinished request or leaked lease")
    require({q["request_key"]:q["attempts"] for q in requests if q["attempts"]!=1}=={crashed_key:2},
            "Exactly the killed request must be retried once")
    require({x["request_key"] for x in cases}=={q["request_key"] for q in requests},"Case/request mismatch")
    spans=0
    for row in cases:
        report=Report.model_validate(row["report"])
        require(tuple(report.graph_path)==NODES,"Unexpected graph route")
        require(tuple(s.node for s in report.trace)==NODES,"Missing or mismatched trace spans")
        require(all(s.result=="ok" and s.duration_ms >= 0 for s in report.trace),"Invalid trace duration")
        spans+=len(report.trace)
    return {"retried_requests":1,"recovered_request_key":crashed_key,"trace_spans":spans,"case_count":10}


def local_metrics(url):
    with urlopen(url,timeout=8) as response:
        families=list(text_string_to_metric_families(response.read().decode()))
    return [(s.name,s.labels,s.value) for f in families for s in f.samples]


def monitoring_gate():
    expected={
        'up{job="cdc"}':1,
        'up{job="investigation-worker"}':1,
        'up{job="case-api"}':1,
        'banking_cdc_ready{job="cdc"}':1,
        'banking_investigation_worker_ready{job="investigation-worker"}':1,
        'banking_investigation_queue{job="case-api",state="REVIEW_REQUIRED"}':10,
        'banking_investigation_queue{job="case-api",state="PENDING"}':0,
        'banking_investigation_queue{job="case-api",state="PROCESSING"}':0,
        'banking_investigation_queue{job="case-api",state="ERROR"}':0,
        'banking_investigation_cases{job="case-api",outcome="FAILED_PAYMENT_CONFIRMED"}':9,
        'banking_investigation_cases{job="case-api",outcome="REPLICA_MATCHES_NOW"}':1,
        'banking_investigation_retried_requests{job="case-api"}':1,
        'banking_investigation_expired_leases{job="case-api"}':0,
        'sum(banking_investigation_worker_cases_total{job="investigation-worker"})':10,
        'sum(banking_investigation_node_seconds_count{job="investigation-worker",result="ok"})':60,
    }
    for node in NODES:
        expected[f'banking_investigation_node_seconds_count{{job="investigation-worker",node="{node}",result="ok"}}']=10
    actual=eventually(lambda:expect_metrics(expected))
    def traffic():
        cdc=scalar('sum(banking_cdc_records_total{job="cdc"})')
        success=scalar('banking_case_api_requests_total{job="case-api",route="/cases/{case_id}",status="200"}')
        missing=scalar('banking_case_api_requests_total{job="case-api",route="/cases/{case_id}",status="404"}')
        latency=scalar('banking_case_api_seconds_count{job="case-api",route="/cases/{case_id}"}')
        require(cdc>0 and success>=10 and missing>=1 and latency>=11,"Missing observed API/CDC traffic")
        return {"cdc_records":cdc,"api_detail_success":success,"api_detail_missing":missing,"api_detail_latency_samples":latency}
    traffic_counts=eventually(traffic)
    password=os.environ.get("GRAFANA_PASSWORD","local_grafana_only")
    auth="Basic "+base64.b64encode(("admin:"+password).encode()).decode()
    def dashboard():
        ds=json_get(GRAFANA+"/api/datasources/uid/"+DATASOURCE_UID,auth)
        board=json_get(GRAFANA+"/api/dashboards/uid/"+DASHBOARD_UID,auth)["dashboard"]
        require(ds["type"]=="prometheus" and ds["url"]==PROMETHEUS,"Wrong provisioned datasource")
        require(board["uid"]==DASHBOARD_UID and len(board["panels"])==14,"Dashboard missing panels")
        require(all(t["datasource"]["uid"]==DATASOURCE_UID for p in board["panels"] for t in p["targets"]),"Panel datasource mismatch")
        proxy=GRAFANA+"/api/datasources/proxy/uid/"+DATASOURCE_UID
        value=scalar('sum(banking_investigation_cases{job="case-api"})',proxy,auth)
        require(value==10,"Grafana datasource query did not return ten cases")
        return {"uid":board["uid"],"panels":len(board["panels"]),"datasource_uid":ds["uid"],"proxied_case_count":value}
    grafana=eventually(dashboard)
    return {"prometheus":actual,"observed_traffic":traffic_counts,"grafana":grafana}


def main():
    p=argparse.ArgumentParser()
    p.add_argument("mode",choices=["snapshot","queue","report"])
    p.add_argument("args",nargs="*")
    args=p.parse_args()
    if args.mode=="snapshot":
        print(json.dumps(snapshot(allow_reclaim=True),sort_keys=True))
    elif args.mode=="queue":
        state,count=args.args
        require(state in ("PENDING","PROCESSING","REVIEW_REQUIRED","ERROR"),"Unknown state")
        expr=f'banking_investigation_queue{{job="case-api",state="{state}"}}'
        eventually(lambda:expect_metrics({expr:int(count)}),timeout=60)
        print(f"M4_QUEUE_OBSERVED={state}:{count}")
    else:
        before,after,repeated,retrieval,api,crashed_key=args.args
        core=acceptance(*(json.loads(x) for x in (before,after,repeated,retrieval,api)))
        require(core["status"]=="PASS","M4 requires learned retrieval")
        recovery=recovery_record(crashed_key)
        monitoring=monitoring_gate()
        print("M4_ACCEPTANCE="+json.dumps({"status":"PASS","core_checks":core["checks"],
              "state_fingerprint":core["state_fingerprint"],"recovery":recovery,"monitoring":monitoring,
              "live_llm_calls":0},sort_keys=True),flush=True)


if __name__=="__main__":
    main()
