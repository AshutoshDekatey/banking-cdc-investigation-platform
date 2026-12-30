# Verification evidence

## Executed in the authoring workspace

- Python 3.12 and PostgreSQL 16.2 with the repository SQL applied to two disposable instances. All 26 Pytest cases passed, including transactional rollback, duplicate and out-of-order changes, delete precedence, poison quarantine, and Kafka topic registration.
- FastAPI and PostgreSQL lifecycle smoke test with 120 synthetic transactions. Duplicate and stale writes were rejected. Reconciliation detected 108 missing active rows. Backfill brought exceptions to zero, including on repeat execution.
- Native integration used PostgreSQL 16.2, Debezium PostgreSQL connector 3.1.2.Final, Apache Kafka 4.1.2, and the repository API and consumer. The initial snapshot loaded 20 rows. Live CDC and outage-recovery drills brought the workload to 160 created payments across all scenarios, with 148 current rows and 12 delete markers. The consumer retried the unavailable target, resumed after restart, and recovered after stopping and starting Kafka.
- Both consumer groups reached offsets `[118, 99, 81]` across the three partitions. Before and after replay, source and target state matched with zero exceptions and the same financial aggregates. The target retained 285 accepted receipts, 12 tombstone receipts, and one quarantined record.
- dbt Core 1.9.8 with PostgreSQL adapter 1.9.0. All six views built and all 12 data tests passed. Independent source SQL matched the daily, settled, failed, and account aggregates.
- Airflow 2.10.5 ran all tasks in both DAGs via `DAG.test()` using local metadata and real PostgreSQL source and target instances.

## Docker variant

The authoring environment lacked a Docker engine. The native integration used Apache Kafka. GitHub Actions runs the separate Compose suite with Redpanda. See the pull request checks for its status. The optional Airflow Compose deployment has its own startup instructions in the [runbook](RUNBOOK.md).

## v0.2 M1 — owner-reported Compose acceptance (2026-12-30)

[Recorded terminal output](../reports/m1-user-acceptance.json) establishes that
the exact-state milestone gate passed: 148 active source and target rows, 12
delete markers, 285 accepted receipts, 12 tombstones, one poison record, and an
unchanged fingerprint across replay and backfill. This was run by the project
owner; cleanup output was not supplied.

## v0.2 M2 — native PostgreSQL and Airflow task execution

[Native acceptance marker](../reports/m2-native-acceptance.json): the five real
Airflow 2.10.5 DAG.test() runs against two disposable PostgreSQL 16.2 instances
produced the expected successful/failed/failed/successful/successful sequence.
The test seeded equivalent synthetic source/replica rows directly via SQL,
not through a broker; the native run did not exercise Compose, CDC or the actual scheduler.

## v0.2 M2 — owner-reported Compose acceptance (2026-12-30)

[Recorded acceptance](../reports/m2-user-acceptance.json): PASS with 27 active
source and target rows, three delete markers, nine failed-payment requests,
one missing-target request and zero duplicate requests. Five real scheduler
runs produced the expected detection, repeated trigger and exact-state repair.
The owner reported the result; final cleanup was not supplied.

## v0.2 M3 — native learned retrieval and case integration

[Native acceptance and retrieval report](../reports/m3-native-acceptance.json):
47 tests against disposable PostgreSQL, actual learned 384-dimensional MiniLM
ONNX embeddings, embedded Qdrant, eight independent retrieval queries (8/8
hits@4, MRR@4 0.7917), ten durable review cases with exact-state and duplicate
checks, and actual read-only HTTP API. Source and replica were directly seeded
with synthetic records (no native broker in this run). Docker/Qdrant-server/CDC
and optional live LLM verification are still pending for M3.

## v0.2 M3 — owner-reported Compose and live advisory acceptance (2026-12-30)

[Terminal markers](../reports/m3-user-acceptance.json) record two successful core runs: ten durable review cases, zero duplicates, 8/8 retrieval hits@4, MRR@4 0.7917, preserved evidence and financial state, read-only API. A separate optional live gpt-4o-mini call passed structured outcome and citation validation (350 prompt + 181 completion tokens); it did not modify the case. Free-form advisory remains unverified. Owner cleanup log shows disposable containers and volumes removed.

## v0.2 M4 — native recovery, traces and metric exposition

[Native result](../reports/m4-native-acceptance.json): 52 tests passed against two disposable PostgreSQL 16.2 instances; real MiniLM embeddings and embedded Qdrant. One actual worker subprocess was killed after acquiring a lease. Its lease expired naturally, and the replacement worker processing loop committed ten cases with exactly one retry, no duplicate cases, unchanged state/evidence, and 60 persisted graph spans. Real Uvicorn API exposed measured queue/case gauges and detail response counts; worker metrics were inspected in the native replacement loop. The fixture seeded synthetic rows directly rather than through CDC. The first native attempt encountered model-host lookup with offline mode; the successful rerun explicitly uses the cached model. Real Prometheus scrape and Grafana dashboard/proxy verification require the separate owner Compose gate.

## v0.2 M4 — owner-reported Compose, live monitoring and recovery (2026-12-30)

[Owner terminal marker](../reports/m4-user-acceptance.json): PASS, 64 CDC records, three live Prometheus targets (CDC, worker and case API), zero pending/processing/error requests, ten human-review cases, one recovered lease and 60 timed graph nodes. Grafana returned its 14-panel provisioned dashboard and proxied a live query yielding ten cases; the owner visually checked Grafana and reported executing scoped cleanup. No live LLM call was made in M4.

## v0.2 M5 — native API/release-probe integration and manifest contract

[Native result](../reports/m5-native-acceptance.json): 57 regression tests with disposable PostgreSQL 16.2, actual learned retrieval, ten durable cases and real read-only HTTP. Six Uvicorn processes exposed distinct release/instance identities; a native round-robin HTTP proxy switched upstream sets r1 → r2 → r1. Continuous reads: 48 successes, zero errors, identical case fingerprint, unchanged exact financial/queue/case snapshot. Direct process liveness returned 200 and the deliberate bad readiness path returned 404. This is not actual Kubernetes: SQL seeding substitutes for native CDC, and no kind/Deployment/Service/EndpointSlice controller was run in the authoring environment. The full isolated kind test is for the owner to execute.

## v0.2 M5 — owner-reported infrastructure failure and repair (2026-12-30)

[Failure record](../reports/m5-image-import-failure.json): both owner runs stopped during a bulk Docker-to-kind containerd import (content digest ... not found). No banking workloads were deployed; first run cleaned up, second retained. The issue matches the known kind image-store/platform import failure. The repair uses per-image node-platform archive loading, exact CRI tag inspection, direct registry pull for public images and direct Buildx archive fallback for local images. Seven mocked CLI transport regressions and shell syntax checks passed. The subsequent owner Docker/kind rerun and full acceptance passed; see the following entry. M1–M4 evidence is unchanged.

## v0.2 M5 — owner-reported actual Kubernetes acceptance (2026-12-30)

[Owner terminal evidence](../reports/m5-user-acceptance.json): PASS. Seven image tags confirmed in the kind node after the repair, 64 regression tests passed, actual source-to-CDC-to-case stack created ten unique cases. The Kubernetes phases initial/recovered/updated/blocked/rolled_back each exposed three Ready replicas through the same ClusterIP and Service UID. The deleted Pod was replaced, R2 image deployed, the bad readiness Pod was excluded while still alive, and rollback restored original R1 image. Continuous in-cluster HTTP reads: 283 successful samples over 74.78 seconds, zero errors, unchanged case fingerprint and financial/CDC/queue/case state. Owner output includes scoped cluster cleanup PASS. The reported observations were also re-evaluated successfully using the repository final gate; raw before/after snapshots were not separately supplied. This is a single-node local demonstration, not a production availability guarantee. All five flagship project milestones have now passed the owner gates.
