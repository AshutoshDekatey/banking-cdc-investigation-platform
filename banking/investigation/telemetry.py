"""Bounded Prometheus labels and read-only durable operational metrics."""
import psycopg
from prometheus_client import Counter, Gauge, Histogram, CollectorRegistry, generate_latest
from prometheus_client.core import GaugeMetricFamily

from banking.config import dsn

WORKER_READY = Gauge("banking_investigation_worker_ready", "One when the worker has loaded its policy index")
WORKER_CASES = Counter("banking_investigation_worker_cases", "Committed cases in this worker process", ["outcome"])
WORKER_FAILURES = Counter("banking_investigation_worker_failures", "Failed case attempts in this worker process")
WORKER_DURATION = Histogram("banking_investigation_worker_seconds", "Claim-to-completion attempt duration", ["result"])
NODE_DURATION = Histogram("banking_investigation_node_seconds", "LangGraph node duration", ["node", "result"])
API_REQUESTS = Counter("banking_case_api_requests", "Case API requests", ["route", "status"])
API_DURATION = Histogram("banking_case_api_seconds", "Case API request duration", ["route"])

STATES = ("PENDING", "PROCESSING", "REVIEW_REQUIRED", "ERROR")
OUTCOMES = ("FAILED_PAYMENT_CONFIRMED", "REPLICA_MISMATCH_PERSISTS", "REPLICA_MATCHES_NOW",
            "EVIDENCE_CHANGED", "INSUFFICIENT_EVIDENCE")


def route_label(path):
    if path in ("/live", "/health", "/cases", "/metrics", "/openapi.json"):
        return path
    if path.startswith("/cases/") and path.count("/") == 2:
        return "/cases/{case_id}"
    return "other"


def durable_counts():
    # One consistent snapshot; no DB mutation, case IDs or financial values in labels.
    with psycopg.connect(dsn("target"), connect_timeout=3) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '3s'")
        states = dict(conn.execute("SELECT state,count(*) FROM ops.investigation_requests GROUP BY state"))
        outcomes = dict(conn.execute("SELECT report->>'outcome',count(*) FROM ops.investigation_cases GROUP BY 1"))
        retried, expired = conn.execute("""SELECT count(*) FILTER (WHERE attempts > 1),
            count(*) FILTER (WHERE state='PROCESSING' AND lease_until <= clock_timestamp())
            FROM ops.investigation_requests""").fetchone()
    return states, outcomes, retried, expired


class DurableCollector:
    def collect(self):
        states, outcomes, retried, expired = durable_counts()
        queue = GaugeMetricFamily("banking_investigation_queue", "Durable request counts by state", labels=["state"])
        for state in STATES:
            queue.add_metric([state], states.get(state, 0))
        yield queue
        cases = GaugeMetricFamily("banking_investigation_cases", "Durable case counts by outcome", labels=["outcome"])
        for outcome in OUTCOMES:
            cases.add_metric([outcome], outcomes.get(outcome, 0))
        yield cases
        yield GaugeMetricFamily("banking_investigation_retried_requests", "Durable requests with multiple attempts", value=retried)
        yield GaugeMetricFamily("banking_investigation_expired_leases", "Processing requests with expired leases", value=expired)


def api_metrics():
    registry = CollectorRegistry()
    registry.register(DurableCollector())
    return generate_latest() + generate_latest(registry)
