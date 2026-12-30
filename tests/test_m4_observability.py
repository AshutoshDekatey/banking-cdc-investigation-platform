import json
from pathlib import Path
from prometheus_client.parser import text_string_to_metric_families
import pytest

pytest.importorskip("langgraph")
from banking.investigation import telemetry, m4_acceptance
from banking.investigation.schemas import TraceSpan
from banking.investigation.storage import claim


def test_durable_metric_values_and_label_cardinality(monkeypatch):
    monkeypatch.setattr(telemetry,"durable_counts",lambda:(
        {"REVIEW_REQUIRED":10},{"FAILED_PAYMENT_CONFIRMED":9,"REPLICA_MATCHES_NOW":1},1,0))
    samples={(s.name,tuple(sorted(s.labels.items()))):s.value
             for f in text_string_to_metric_families(telemetry.api_metrics().decode()) for s in f.samples}
    assert samples["banking_investigation_queue",(("state","REVIEW_REQUIRED"),)]==10
    assert samples["banking_investigation_queue",(("state","PENDING"),)]==0
    assert samples["banking_investigation_cases",(("outcome","FAILED_PAYMENT_CONFIRMED"),)]==9
    assert samples["banking_investigation_retried_requests",()]==1
    assert telemetry.route_label("/cases/a-unique-id")=="/cases/{case_id}"
    assert telemetry.route_label("/random/unique/user/input")=="other"


def test_metrics_endpoint_unavailable_is_not_a_false_zero(monkeypatch):
    import psycopg
    from fastapi.testclient import TestClient
    from banking.investigation.api import app
    def failed():
        raise psycopg.OperationalError("Database unavailable")
    monkeypatch.setattr(telemetry,"durable_counts",failed)
    assert TestClient(app).get("/metrics").status_code==503


def test_trace_span_and_invalid_lease():
    assert TraceSpan(node="intake",duration_ms=0.1).result=="ok"
    for value in (-1,float("inf"),float("nan")):
        with pytest.raises(ValueError):
            TraceSpan(node="intake",duration_ms=value)
    with pytest.raises(ValueError):
        TraceSpan(node="unbounded_user_label",duration_ms=1)
    for value in (0,601,"10"):
        with pytest.raises(ValueError):
            claim(value)


def test_dashboard_contract():
    dashboard=json.loads(Path("monitoring/grafana/dashboards/banking.json").read_text())
    assert dashboard["uid"]==m4_acceptance.DASHBOARD_UID
    assert len(dashboard["panels"])==14
    assert len({p["id"] for p in dashboard["panels"]})==14
    assert all(t["datasource"]["uid"]==m4_acceptance.DATASOURCE_UID for p in dashboard["panels"] for t in p["targets"])
    config=Path("monitoring/prometheus.yml").read_text()
    for target in ("consumer:9100","agent-worker:9200","agent-api:8001"):
        assert target in config


def test_prometheus_query_does_not_pass_on_missing_or_wrong_metric(monkeypatch):
    monkeypatch.setattr(m4_acceptance,"scalar",lambda *a:9)
    with pytest.raises(AssertionError):
        m4_acceptance.expect_metrics({"case_count":10})
