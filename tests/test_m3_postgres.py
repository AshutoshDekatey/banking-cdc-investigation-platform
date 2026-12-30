import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from datetime import datetime, timezone
import psycopg
import pytest

pytest.importorskip("langgraph")
from banking.config import dsn
from banking.operations import request_for, enqueue_requests
from banking.investigation.storage import claim, complete, LostLease, list_cases
from banking.investigation.graph import Investigator
from banking.investigation.rag import PolicyIndex, TestEncoder
from banking.investigation.api import app
from fastapi.testclient import TestClient

pytestmark=pytest.mark.skipif(os.getenv("BANKING_TEST_SQL")!="1",reason="Requires disposable target PostgreSQL")


def test_claim_expiry_atomic_completion_and_api():
    key=uuid4()
    row={"transaction_id":key,"account_id":uuid4(),"amount_minor":1234,"currency":"USD","status":"failed",
         "created_at":datetime(2026,12,30,tzinfo=timezone.utc),"updated_at":datetime(2026,12,30,tzinfo=timezone.utc),"version":2}
    request=request_for(key,"PAYMENT_FAILED","FAILED_STATUS",row,row)
    with psycopg.connect(dsn("target")) as conn:
        assert conn.execute("SELECT count(*) FROM ops.investigation_requests").fetchone()==(0,)
        audit=conn.execute("INSERT INTO ingest.reconciliation_runs(source_count,target_count,exception_count) VALUES(1,1,0) RETURNING run_id").fetchone()[0]
        assert enqueue_requests(conn,audit,[request])==1
    ix=PolicyIndex(encoder=TestEncoder())
    try:
        ix.ingest()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:claim(),range(2)))
        assert sum(r is not None for r in results)==1
        first=next(r for r in results if r is not None)
        assert first["request_key"]==request.request_key and first["attempts"]==1
        assert claim() is None
        with psycopg.connect(dsn("target")) as conn:
            conn.execute("UPDATE ops.investigation_requests SET lease_until=clock_timestamp()-interval '1 second' WHERE request_key=%s",(request.request_key,))
        second=claim()
        assert second["attempts"]==2 and first["lease_token"]!=second["lease_token"]
        report=Investigator(ix,lambda _:{"status":"ok","source":row,"target":row}).run(second)
        with pytest.raises(LostLease): complete(first,report)
        complete(second,report)
        assert claim() is None and len(list_cases())==1
        with pytest.raises(LostLease): complete(second,report)
        client=TestClient(app)
        assert client.get("/health").json()=={"status":"ok"}
        assert client.get("/cases").json()==[report]
        assert client.get("/cases/"+report["case_id"]).json()==report
        assert client.get("/cases/"+str(uuid4())).status_code==404
        assert client.post("/cases").status_code==405
    finally:
        ix.close()
        with psycopg.connect(dsn("target")) as conn:
            conn.execute("DELETE FROM ops.investigation_cases WHERE request_key=%s",(request.request_key,))
            conn.execute("DELETE FROM ops.investigation_requests WHERE request_key=%s",(request.request_key,))
            conn.execute("DELETE FROM ingest.reconciliation_runs WHERE run_id=%s",(audit,))
