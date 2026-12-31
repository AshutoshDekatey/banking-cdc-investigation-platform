# Real-Time Intelligent Banking Operations Platform

A fictional bank streams committed PostgreSQL transaction changes into analytical PostgreSQL. FastAPI generates source activity, Debezium tails the WAL, Redpanda transports keyed events, and a Python consumer materializes versioned state. dbt exposes SQL analytics. Optional Airflow workflows reconcile the replica and repair missing active rows. The M3 worker re-reads queued exceptions, retrieves approved policy and creates human-review cases.

```mermaid
flowchart TD
    API[FastAPI] --> SRC[Operational PostgreSQL]
    SRC --> CDC[Debezium]
    CDC --> BROKER[Redpanda]
    BROKER --> SINK[Python consumer]
    SINK --> PG[Analytical PostgreSQL]
    PG --> DBT[dbt SQL views]
    AF[Airflow reconciliation] --> SRC
    AF --> PG
    AF --> Q[Durable investigation requests]
    Q --> AI[LangGraph investigation worker]
    AI --> RAG[Qdrant + BM25 policy retrieval]
    AI --> CASE[Durable review cases]
    CASE --> CASEAPI[Read-only FastAPI]
    SINK --> PROM[Prometheus]
    AI --> PROM
    CASEAPI --> PROM
    PROM --> GRAF[Grafana]
```

**New to the project?** [Read the complete ELI5 architecture and milestone guide](docs/ELI5.md).

## Flagship development — v0.2 (all five milestones verified)

This branch expands the verified v0.1 streaming foundation into an intelligent
operations platform. Read the [milestone plan and M1 acceptance](docs/versions/0.2.0.md).
The full local integration gate is:

```bash
bash scripts/integration.sh
```

M1 and M2 have passed in the owner's WSL/Compose environment. The M2 durable
request queue and Airflow orchestration acceptance:

```bash
bash scripts/m2_integration.sh
```

See the [M2 runbook and contract](docs/M2.md). M3 implements LangGraph,
read-only tools, pretrained ONNX embeddings, hybrid Qdrant/BM25 retrieval, durable
case creation and an API. Native and owner Compose acceptance passed; the
optional live LLM call also passed structured validation:

```bash
bash scripts/m3_integration.sh
```

See [M3 implementation and runbook](docs/M3.md). M4 adds Prometheus, Grafana,
durable LangGraph stage traces, metrics and a real worker-crash recovery drill:

```bash
KEEP_STACK=1 bash scripts/m4_integration.sh
```

See [M4 implementation and runbook](docs/M4.md). The owner Compose monitoring
gate passed, including Grafana. M5 adds the isolated local Kubernetes deployment:

```bash
bash scripts/m5_integration.sh
```

See [M5 implementation and runbook](docs/M5.md). It deploys the actual CDC and
investigation path in kind and verifies three API replicas, routing, pod
replacement, rolling release, unready-pod exclusion and rollback. The owner
Kubernetes gate passed after the [image-loading repair](docs/M5.md#docker-desktop-image-import-troubleshooting): 64 regression tests, all seven images, three Ready API replicas, stable ClusterIP, pod replacement, failed-readiness exclusion and successful rollback. The in-cluster client made 283 reads in 74.78 seconds with zero errors and unchanged case/financial state. [M5 acceptance and cleanup](reports/m5-user-acceptance.json). There are no paid LLM calls by default.

## M6 — Advisory quality evaluation (final live iteration: FAIL, 2/6)

A separate opt-in [DeepEval evaluation suite](docs/M6-EVALS.md) uses the same
M3 advisory-generation contract over six curated synthetic review scenarios.
It tests exact JSON/citation invariants, faithfulness, case safety/correctness
and rejection of an unsafe fabricated refund. No operational stack restart
or financial writes are required. Authoring regression and metric-adapter
tests passed. The owner-reported [live baseline](docs/evidence/m6-advisory-baseline.json)
validated all six structured contracts and rejected the unsafe control, but
only 1/6 cases met both semantic thresholds. The quality gate remains FAIL;
no successful live acceptance is claimed.
Revision 2 aligns generator and evaluator context and makes review steps and
limitations explicit. Thresholds and fixtures are unchanged. The owner-reported
[revision 2 rerun](docs/evidence/m6-advisory-revision2.json) improved joint
acceptance from 1/6 to 4/6, with all six safety scores meeting the threshold.
Two faithfulness failures remain; the overall gate is FAIL.
Revision 3 explicitly distinguishes record comparisons, workflow outcomes,
missing policy and financial-evidence boundaries. The [revision 3 rerun](docs/evidence/m6-advisory-revision3.json)
scored 2/6 (best observed 4/6). All three runs are retained; the quality gate
remains FAIL. Iteration is stopped on these six development fixtures; use
independent holdouts and human review before considering production use.

## Run locally

```bash
cp .env.example .env
docker compose up --build -d --wait --wait-timeout 300
docker compose run --rm tools python -m banking.generate create --count 120
docker compose run --rm tools python -m banking.generate mutate --count 120
docker compose run --rm tools python -m banking.verify state
docker compose run --rm dbt build
docker compose run --rm tools python -m banking.verify aggregates
```

Use a fresh stack or a new seed for each create scenario. The [runbook](docs/RUNBOOK.md) covers Windows/WSL, service inspection, replay, failure drills, and shutdown.

## Design and verification

- At-least-once consumption with transactional receipts and version-guarded target writes. PostgreSQL commits before Kafka offsets advance.
- Amounts use integer minor units. Aggregates group by currency and use the current payment status and UTC creation date.
- [Architecture](docs/ARCHITECTURE.md) · [Setup](docs/SETUP.md) · [CDC and Kafka](docs/CDC_KAFKA.md) · [dbt](docs/DBT.md) · [Airflow](docs/AIRFLOW.md)
- [Testing](docs/TESTING.md) · [Troubleshooting](docs/TROUBLESHOOTING.md) · [Costs](docs/COSTS.md) · [Evidence](docs/EVIDENCE.md)
