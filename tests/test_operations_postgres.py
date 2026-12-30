"""Run only against disposable PostgreSQL with migration 002 applied."""
import os
from uuid import uuid4

import psycopg
import pytest
from banking.config import dsn
from banking.operations import enqueue_requests, plan_requests

pytestmark = pytest.mark.skipif(os.environ.get("BANKING_TEST_SQL") != "1",
                                reason="Requires disposable target PostgreSQL")


def test_request_dedup_preserves_original_and_rolls_back():
    key = uuid4()
    row = {"transaction_id": key, "status": "failed", "version": 2}
    requests = plan_requests({key: row}, {key: row})
    with psycopg.connect(dsn("target")) as conn:
        try:
            def audit():
                return conn.execute("""
                    INSERT INTO ingest.reconciliation_runs(source_count, target_count, exception_count)
                    VALUES (1, 1, 0) RETURNING run_id
                """).fetchone()[0]

            first, second = audit(), audit()
            assert enqueue_requests(conn, first, requests) == 1
            assert enqueue_requests(conn, second, requests) == 0
            assert conn.execute("""
                SELECT first_run_id, state, evidence->>'reason'
                FROM ops.investigation_requests WHERE transaction_id=%s
            """, (key,)).fetchall() == [(first, "PENDING", "FAILED_STATUS")]
        finally:
            conn.rollback()
    with psycopg.connect(dsn("target")) as conn:
        assert conn.execute("SELECT count(*) FROM ops.investigation_requests WHERE transaction_id=%s",
                            (key,)).fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM ingest.reconciliation_runs WHERE run_id IN (%s, %s)",
                            (first, second)).fetchone() == (0,)
