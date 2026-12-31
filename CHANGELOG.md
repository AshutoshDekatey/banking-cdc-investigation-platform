# Changelog

## 0.2.1 — M6 advisory evaluations (final iteration: FAIL, 2/6)

- Reuse the existing M3 LLM advisory request/validator in a bounded opt-in
  DeepEval suite; validate exact outcome, citations and review requirement.
- Evaluate six curated synthetic report fixtures with Faithfulness and G-Eval
  case safety/correctness, plus a fabricated-refund negative control.
- Separate the evaluation environment from the operational images; add
  credential-free tests/CI, explicit live opt-in and a local JSON report.
- Authoring regression passed (67 passed, 4 skipped); all seven isolated
  evaluation tests passed with scripted judge transport.
- Recorded owner-reported live baseline: 6/6 structured contracts and unchanged
  reports; unsafe negative control rejected; 1/6 joint semantic passes. The
  M6 quality gate failed; thresholds and implementation are unchanged.
- Revision 2: use identical bounded generator/judge context, specify human
  reviewer steps and evidence limits, and clarify semantic rubric wording.
  Preserve baseline, fixtures and thresholds; report prompt hash and revision.
  69 regression tests passed (4 skipped), nine isolated eval tests passed;
  owner-reported live rerun improved joint acceptance to 4/6 (from 1/6).
  All six safety scores reached threshold; repaired-replica and no-policy
  faithfulness scores failed. Negative control rejected; gate remains FAIL.
- Revision 3: project bounded historical/current comparison facts, policy
  availability and mandatory human-review context; prohibit unsupported negative
  financial claims. 70 regression tests passed (4 skipped), 10 isolated eval
  tests passed; thresholds and fixtures unchanged. Owner-reported third run
  scored 2/6. Best observed 4/6, overall status FAIL; no further tuning on the
  same six development fixtures.

## 0.2.0 (in progress)

- Preserve the v0.1 streaming baseline and define milestone gates for orchestration,
  AI investigations, observability and local Kubernetes deployment.
- Strengthen the M1 integration drill with exact-state SHA-256 fingerprints and
  a machine-readable acceptance result; test that altered state or receipts fail.
- 31 authoring tests passed, one DB test skipped; owner-reported M1 Compose
  acceptance PASS (148 matched active rows, replay and backfill unchanged).

- Added additive target-only `ops.investigation_requests` migration, immutable
  evidence-based request keys, mismatch/failed-payment classification and
  atomic reconciliation/audit/queue writes.
- Airflow runs now enqueue requests; the legacy CLI remains opt-in. Added a
  scheduler-driven M2 verification with intentional quality failures and
  exact-state/queue checks; native PostgreSQL/Airflow task acceptance passed (41 tests with real PostgreSQL enabled).
- Owner-reported M2 Compose/scheduler acceptance passed: 27 exact active rows,
  ten pending requests, zero duplicates, mismatch detected and repaired.

- M3 adds lease-based queue processing and atomic case persistence, LangGraph
  evidence tools and conditional policy-grounded review reports, MiniLM ONNX
  embeddings and Qdrant/BM25 hybrid retrieval, policy eligibility filters,
  read-only FastAPI, an opt-in one-call LLM advisory, and a no-host-port Compose
  acceptance drill.
- Native PostgreSQL/learned retrieval/API verification: 47 tests, 10 review
  cases, zero duplicates, 8/8 topic hits@4, MRR@4 0.7917; owner Docker gate subsequently passed, including the optional one-call live advisory (gpt-4o-mini, 531 tokens).


- M4 instruments the case API, worker and graph nodes; exposes durable queue,
  case and retry gauges; provisions Prometheus/Grafana with fourteen dashboard
  panels; adds a real process-crash/lease-recovery test with exact-state checks
  and dashboard datasource query checks. Native verification passed (52 tests,
  one recovered request, 60 spans, ten cases); owner Compose gate passed (64 CDC records, three live scrape targets, 14 dashboard panels, successful datasource query, one recovered request).


- M5 adds local Kubernetes manifests, PVCs, isolated kind deployment, a
  three-replica versioned case API, startup/liveness/readiness probes, actual
  Pod/EndpointSlice checks, continuous case reads, a blocked readiness
  deployment and rollback; full final CDC-to-case gate and optional manual CI.
  Native regression and actual HTTP probe integration passed (57 tests, 48
  continuous reads, zero errors); later owner Kubernetes acceptance passed (64 tests and 283 continuous reads without error).

- M5 platform import repair: replace bulk kind load with per-image node-platform
  archives and CRI tag checks; public node-pull and local Buildx archive fallbacks.
  Owner reported missing content digest before workloads were deployed; two
  failed infrastructure attempts are recorded; the repaired loader and final live Kubernetes acceptance passed, including cleanup.
- Added a complete ELI5 architecture, engineering concepts, code map and evidence
  guide for the five milestones.

## 0.1.0

- Added the FastAPI transaction service, PostgreSQL schemas, Debezium registration, and three-partition Redpanda CDC topic.
- Added version-guarded state, transactional receipts, poison quarantine, Prometheus metrics, and replay checks.
- Added dbt analytics, Airflow reconciliation and active-row backfill, a deterministic workload, and GitHub Actions.
