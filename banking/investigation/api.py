"""Read-only local synthetic case API; no case approval or payment mutation."""
import os
from uuid import UUID
from time import perf_counter

from fastapi import FastAPI, HTTPException, Query, Request, Response
import psycopg

from banking.config import dsn
from banking.investigation.storage import get_case, list_cases
from banking.investigation.telemetry import API_REQUESTS, API_DURATION, api_metrics, route_label
from prometheus_client import CONTENT_TYPE_LATEST

app=FastAPI(title="Banking Investigation Cases")


@app.middleware("http")
async def measure(request: Request, call_next):
    route=route_label(request.url.path)
    started=perf_counter()
    status=500
    try:
        response=await call_next(request)
        status=response.status_code
        if os.getenv("BANKING_RELEASE"):
            response.headers["X-Banking-Release"]=os.environ["BANKING_RELEASE"]
        if os.getenv("POD_NAME"):
            response.headers["X-Banking-Instance"]=os.environ["POD_NAME"]
        return response
    finally:
        API_REQUESTS.labels(route,str(status)).inc()
        API_DURATION.labels(route).observe(perf_counter()-started)


@app.get("/metrics",include_in_schema=False)
def metrics():
    try:
        return Response(api_metrics(),media_type=CONTENT_TYPE_LATEST)
    except psycopg.Error as exc:
        raise HTTPException(503,"Operational metrics database unavailable") from exc


@app.get("/live")
def live():
    # Liveness checks the HTTP process, not a dependent database.
    return {"status":"alive"}


@app.get("/health")
def health():
    try:
        with psycopg.connect(dsn("target")) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT 1 FROM ops.investigation_cases LIMIT 1")
    except psycopg.Error as exc:
        raise HTTPException(503,"Case database unavailable") from exc
    return {"status":"ok"}


@app.get("/cases")
def cases(limit:int=Query(100,ge=1,le=100)):
    return list_cases(limit)


@app.get("/cases/{case_id}")
def case(case_id:UUID):
    report=get_case(case_id)
    if report is None: raise HTTPException(404,"Case not found")
    return report
