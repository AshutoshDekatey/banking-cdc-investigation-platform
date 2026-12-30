"""Read-only local synthetic case API; no case approval or payment mutation."""
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query
import psycopg

from banking.config import dsn
from banking.investigation.storage import get_case, list_cases

app=FastAPI(title="Banking Investigation Cases")


@app.get("/health")
def health():
    with psycopg.connect(dsn("target")) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT 1 FROM ops.investigation_cases LIMIT 1")
    return {"status":"ok"}


@app.get("/cases")
def cases(limit:int=Query(100,ge=1,le=100)):
    return list_cases(limit)


@app.get("/cases/{case_id}")
def case(case_id:UUID):
    report=get_case(case_id)
    if report is None: raise HTTPException(404,"Case not found")
    return report
