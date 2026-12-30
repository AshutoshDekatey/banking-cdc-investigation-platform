"""Claim requests from PostgreSQL and automatically persist human-review cases."""
import argparse
import json
import os
import time
from urllib.request import urlopen

from banking.investigation.evaluate import evaluate
from banking.investigation.graph import Investigator
from banking.investigation.rag import make_index
from banking.investigation.storage import claim, complete, fail, LEASE_SECONDS
from banking.investigation.telemetry import WORKER_READY, WORKER_CASES, WORKER_FAILURES, WORKER_DURATION
from prometheus_client import start_http_server


def process_one(engine, lease_seconds=LEASE_SECONDS, pause_after_claim=False):
    item=claim(lease_seconds)
    if item is not None and pause_after_claim:
        # Only the explicit isolated acceptance probe uses this flag.
        print(json.dumps({"event":"m4_claim_paused","request_key":item["request_key"]}),flush=True)
        while True:
            time.sleep(1)
    started=time.perf_counter()
    if item is None: return None
    try:
        report=engine.run(item)
        complete(item,report)
        WORKER_CASES.labels(report["outcome"]).inc()
        WORKER_DURATION.labels("committed").observe(time.perf_counter()-started)
        print(json.dumps({"event":"case_created","request_key":item["request_key"],
                          "outcome":report["outcome"],"case_id":report["case_id"],
                          "retrieval_mode":report["retrieval_mode"]}),flush=True)
        return True
    except Exception as exc:
        WORKER_FAILURES.inc()
        WORKER_DURATION.labels("error").observe(time.perf_counter()-started)
        fail(item,exc)
        message=str(exc)
        for key in ("SOURCE_PASSWORD","TARGET_PASSWORD","OPENAI_API_KEY"):
            secret=os.getenv(key)
            if secret: message=message.replace(secret,"[REDACTED]")
        print(json.dumps({"event":"investigation_failed","error_type":type(exc).__name__,
                          "diagnostic":message[:500],"request_key":item["request_key"]}),flush=True)
        return False


def main():
    p=argparse.ArgumentParser()
    p.add_argument("mode",choices=["drain","watch","evaluate"])
    p.add_argument("--lease-seconds",type=int,default=LEASE_SECONDS,choices=range(1,601),metavar="1..600")
    p.add_argument("--pause-after-claim",action="store_true",help="Isolated M4 crash test only")
    args=p.parse_args()
    if args.pause_after_claim and args.mode!="watch":
        p.error("--pause-after-claim requires watch mode")
    if args.mode=="watch":
        start_http_server(9200)
    url=os.getenv("M3_QDRANT_URL")
    if url:
        for _ in range(30):
            try:
                with urlopen(url.rstrip("/")+"/",timeout=2): pass
                break
            except OSError:
                time.sleep(2)
        else:
            raise RuntimeError("Qdrant did not become available")
    index=make_index()
    try:
        count=index.ingest()
        print(json.dumps({"event":"policy_index_ready","chunks":count,"mode":index.encoder.name}),flush=True)
        if args.mode=="evaluate":
            print("M3_RETRIEVAL="+json.dumps(evaluate(index),sort_keys=True),flush=True)
            return
        engine=Investigator(index)
        WORKER_READY.set(1)
        cases=errors=0
        while True:
            result=process_one(engine,args.lease_seconds,args.pause_after_claim)
            if result is None:
                if args.mode=="drain": break
                time.sleep(2)
            elif result:
                cases+=1
            else:
                errors+=1
                time.sleep(2)
        print("M3_WORKER="+json.dumps({"cases_created":cases,"failed_attempts":errors,"embedding_mode":index.encoder.name}),flush=True)
        if errors: raise SystemExit(1)
    finally:
        WORKER_READY.set(0)
        index.close()


if __name__=="__main__":
    main()
