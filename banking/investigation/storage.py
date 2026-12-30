"""Durable claim/lease and atomic case creation in the target database."""
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from banking.config import dsn
from banking.investigation.schemas import Report

MAX_ATTEMPTS = 3
LEASE_SECONDS = 120


class LostLease(RuntimeError):
    pass


def claim(lease_seconds=LEASE_SECONDS):
    if not isinstance(lease_seconds, int) or not 1 <= lease_seconds <= 600:
        raise ValueError("Lease duration must be 1–600 seconds")
    token = uuid4()
    with psycopg.connect(dsn("target"), row_factory=dict_row) as conn:
        # Mark exhausted abandoned leases terminal instead of leaving stuck rows.
        conn.execute("""
            UPDATE ops.investigation_requests
            SET state='ERROR', lease_token=NULL, lease_until=NULL, last_error='LeaseExpired'
            WHERE state='PROCESSING' AND lease_until <= clock_timestamp() AND attempts >= %s
        """, (MAX_ATTEMPTS,))
        return conn.execute("""
            WITH candidate AS (
                SELECT request_key FROM ops.investigation_requests
                WHERE attempts < %s AND (state='PENDING'
                    OR (state='PROCESSING' AND lease_until <= clock_timestamp()))
                ORDER BY queued_at, request_key
                FOR UPDATE SKIP LOCKED LIMIT 1
            )
            UPDATE ops.investigation_requests q
            SET state='PROCESSING', attempts=q.attempts+1, lease_token=%s,
                lease_until=clock_timestamp() + make_interval(secs => %s),
                last_error=NULL
            FROM candidate c WHERE q.request_key=c.request_key
            RETURNING q.*
        """, (MAX_ATTEMPTS, token, lease_seconds)).fetchone()


def complete(claimed, raw_report):
    report = Report.model_validate(raw_report)
    if report.request_key != claimed["request_key"] or report.transaction_id != claimed["transaction_id"]:
        raise ValueError("Report/request identity mismatch")
    with psycopg.connect(dsn("target"), row_factory=dict_row) as conn:
        locked = conn.execute("""
            SELECT request_key FROM ops.investigation_requests WHERE request_key=%s
            AND state='PROCESSING' AND lease_token=%s AND lease_until > clock_timestamp()
            FOR UPDATE
        """, (report.request_key, claimed["lease_token"])).fetchone()
        if locked is None:
            raise LostLease("Lease expired or replaced")
        conn.execute("""
            INSERT INTO ops.investigation_cases(request_key, case_id, report)
            VALUES (%s,%s,%s)
        """, (report.request_key, report.case_id, Jsonb(report.model_dump(mode="json"))))
        conn.execute("""
            UPDATE ops.investigation_requests SET state='REVIEW_REQUIRED',
                lease_token=NULL, lease_until=NULL, last_error=NULL WHERE request_key=%s
        """, (report.request_key,))


def fail(claimed, exc):
    # Only the current, unexpired lease can release/retry the request.
    with psycopg.connect(dsn("target")) as conn:
        conn.execute("""
            UPDATE ops.investigation_requests
            SET state=CASE WHEN attempts >= %s THEN 'ERROR' ELSE 'PENDING' END,
                lease_token=NULL, lease_until=NULL, last_error=%s
            WHERE request_key=%s AND state='PROCESSING' AND lease_token=%s
                AND lease_until > clock_timestamp()
        """, (MAX_ATTEMPTS, type(exc).__name__[:100], claimed["request_key"], claimed["lease_token"]))


def get_case(case_id):
    with psycopg.connect(dsn("target"), row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        row = conn.execute("SELECT report FROM ops.investigation_cases WHERE case_id=%s", (case_id,)).fetchone()
        return row["report"] if row else None


def list_cases(limit=100):
    with psycopg.connect(dsn("target"), row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        return [r["report"] for r in conn.execute("""
            SELECT report FROM ops.investigation_cases ORDER BY created_at, case_id LIMIT %s
        """, (limit,)).fetchall()]
