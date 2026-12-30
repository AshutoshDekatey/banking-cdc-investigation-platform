"""Claim requests from PostgreSQL and automatically persist human-review cases."""
import argparse
import json
import os
import time
from urllib.request import urlopen

from banking.investigation.evaluate import evaluate
from banking.investigation.graph import Investigator
from banking.investigation.rag import make_index
from banking.investigation.storage import claim, complete, fail


def process_one(engine):
    item=claim()
    if item is None: return None
    try:
        report=engine.run(item)
        complete(item,report)
        print(json.dumps({"event":"case_created","request_key":item["request_key"],
                          "outcome":report["outcome"],"case_id":report["case_id"],
                          "retrieval_mode":report["retrieval_mode"]}),flush=True)
        return True
    except Exception as exc:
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
    args=p.parse_args()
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
        cases=errors=0
        while True:
            result=process_one(engine)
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
        index.close()


if __name__=="__main__":
    main()
