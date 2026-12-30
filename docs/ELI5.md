# Real-Time Intelligent Banking Operations Platform — ELI5

**Start here.** This guide explains the business problem, the architecture, the
tools, the code, and what each milestone actually proved. All payments, accounts
and policies are fictional. The project is not a real bank, and no agent moves
money or approves a payment.

## 1. What did we build?

Imagine a bank with two systems.

- The **operational system** records a payment when it is created, updated,
  settled, failed, reversed or deleted in this test environment.
- The **analytical system** creates reports and investigates payment problems. It
  needs its own up-to-date copy, so reporting does not repeatedly query and
  burden the operational database.

Now ask four questions:

1. How can we copy every committed payment *change* without copying the entire
   transaction table every minute?
2. How can we detect whether a payment genuinely failed, or whether our
   analytical copy is merely incomplete?
3. How can an investigation assistant read the right evidence and approved policy,
   explain what happened, and prepare a case for a human?
4. How can we tell whether the system is working, recover interrupted work, and
   deploy an API without disrupting access to cases?

This repository connects those four problems into one platform.

> One sentence: stream payment changes into an analytical replica, detect
> exceptions, investigate them using grounded AI workflows, and make the
> resulting service reliable and observable.

## 2. The big picture

```mermaid
flowchart TD
    A["Synthetic payment generator / source API"] --> S["Operational PostgreSQL"]
    S -->|"WAL changes"| D["Debezium connector"]
    D -->|"keyed change events"| K["Redpanda / Kafka topic"]
    K --> C["Python CDC consumer"]
    C --> T["Analytical PostgreSQL"]
    T --> DBT["dbt reporting views"]
    S --> R["Reconciliation / Airflow"]
    T --> R
    R -->|"durable request"| Q["Investigation request queue"]
    Q --> W["LangGraph worker"]
    W --> E["Read-only source/target tool"]
    W --> P["Policy retrieval: MiniLM + Qdrant + BM25"]
    W --> CASE["Durable case + evidence + traces"]
    CASE --> API["Read-only case FastAPI"]
    C --> M["Prometheus"]
    W --> M
    API --> M
    M --> G["Grafana"]
```

There are two separate pipelines. The upper one moves **data**. The lower one
moves **work** (investigation requests). Airflow is not the continuous streaming
engine, and the AI worker is not the payment system.

Docker Compose runs the verified milestones M1–M4 on a laptop. M5 contains a
separate isolated kind/Kubernetes deployment of the core CDC-to-case pipeline
and a replicated case API; its full live Kubernetes acceptance also passed.
M5 does not redeploy Airflow, dbt or Grafana inside Kubernetes.

## 3. M1 — Copy changes reliably (Data Engineering)

### A miniature example

Suppose the source contains this synthetic payment. Amounts are **integer minor
units**, not floating point: USD 100.00 is 10,000 cents.

| Event | Transaction ID | Version | Status | Amount (cents) |
| --- | --- | ---: | --- | ---: |
| Create | payment-A | 1 | pending | 10000 |
| Update | payment-A | 2 | failed | 10000 |
| Correction | payment-A | 3 | settled | 10000 |

Without CDC, a nightly copy might only see version 3. CDC preserves the
individual committed changes as events so a consumer can keep the analytical
copy current.

**PostgreSQL** stores the actual rows. It has a write-ahead log (WAL): a record
of committed database changes used for recovery and replication. **Debezium**
reads the logical replication stream using a PostgreSQL publication and
replication slot. Its initial snapshot captures existing rows, then it follows
new changes.

**Kafka** is a durable stream of messages. This project uses Redpanda, a
Kafka-protocol-compatible broker, rather than a separate Apache Kafka
installation. A **topic** is a named stream; a **partition** is a slice of that
stream; an **offset** is a message position within a partition. A key based on
the transaction UUID sends changes for the same payment to the same partition.
There is no global order between different partitions.

Debezium emits create, update, snapshot and delete envelopes. The Python
consumer reads the event, validates it, and writes its effect into the target
database.

### Why can a simple insert be wrong?

| Situation | What would go wrong | What our implementation does |
| --- | --- | --- |
| Same offset delivered twice | Double application | Unique receipt keyed by topic, partition, offset |
| Old version arrives after a new one | Latest status becomes stale | Guard by version and delete marker |
| Same event comes at a different offset | Duplicate logical effect | Version guard keeps the row stable |
| Delete and its Kafka tombstone arrive | Deleted payment might be resurrected | Preserve soft-delete state; null tombstone records a receipt |
| Invalid message | Consumer repeatedly crashes | Quarantine raw record and receipt atomically |
| Target write fails | Data loss if the offset was committed first | Retry; acknowledge only after successful target transaction |

A simplified sequence:

```mermaid
sequenceDiagram
    participant B as Broker
    participant C as Consumer
    participant T as Target database
    B->>C: Event (partition, offset, payment version)
    C->>T: Begin transaction
    C->>T: Record receipt and update guarded state (or quarantine)
    T-->>C: Commit succeeds
    C->>B: Commit offset
```

If the consumer crashes between the database commit and Kafka offset commit,
Kafka can deliver the event again. The receipt/version guard makes the
**effect** idempotent. This is at-least-once delivery with idempotent effects;
it is not a claim of distributed exactly-once delivery.

The consumer records progress in Kafka and evidence in PostgreSQL. Repeat the
whole retained topic into an existing target and its exact fingerprint should
not change. If topic history expires, an old offset cannot safely be guessed;
a coordinated rebuild/reconciliation is needed.

### dbt: reporting layer

dbt turns SQL SELECT statements into dependency-managed analytics models and
executes tests. This project produces PostgreSQL views for active transactions,
daily currency totals, settled and failed payments, account totals and latest
reconciliation exceptions. They use the latest active state (not historical
end-of-day balances).

The owner verified the actual M1 Compose drill: 148 active source and target
rows; 12 deleted state markers; 285 accepted receipts, 12 tombstones, one
quarantined record. Restart, outage, broker reconnect, dbt, replay and repair
checks passed.

**Code map:** [source SQL](../sql/001_source.sql),
[API](../banking/api.py), [connector bootstrap](../banking/bootstrap.py),
[event parsing](../banking/events.py), [consumer](../banking/consumer.py),
[transactional sink](../banking/sink.py),
[target SQL](../sql/001_target.sql), [dbt models](../analytics/models),
[M1 integration](../scripts/integration.sh).

## 4. M2 — Detect problems and organize work (Orchestration)

A valid copy can contain a payment whose recorded status is failed. That is a
**business exception**. A missing copy of a settled payment is a **data-quality
exception**. They are not the same problem.

**Reconciliation** reads source and target independently, compares active rows
using the original ID, and records the mismatches. Backfill copies missing or
older source rows to the target using the existing version guard. It does not
change the source or settle, refund or reverse a payment.

**Airflow** is like a scheduler with a record of tasks, dependencies and
outcomes. It schedules reconciliation (normally every 15 minutes) and offers
a manually triggered backfill DAG. Actual tasks run compare, report and a
quality check. A genuine replica mismatch fails the quality gate; a correctly
copied failed payment does not.

The compare function also creates a durable request, not an in-memory to-do.

```text
PAYMENT_FAILED            source and target agree, status is failed
RECONCILIATION_MISMATCH   source and target differ (e.g., missing target)
```

Each observation has a canonical evidence JSON record and SHA-256 request
key. Identical evidence hashes to the same key, so retrying a DAG does not
insert another request. A different version/evidence can create a new request.
The original historical observation is never overwritten by repair.

A simplified example:

| Time | Source | Target | Action |
| --- | --- | --- | --- |
| At detection | settled v3 | missing | Store discrepancy, create request |
| After repair | settled v3 | settled v3 | Current mismatch resolved |
| At investigation | settled v3 | settled v3 | Preserve history + explain current agreement |

The original mismatch is a fact even if it has since been corrected. The
request remains available for investigation.

Owner M2 test: five real Airflow scheduler runs; 27 active source/target rows
and 3 deleted markers; nine failed-payment requests plus one mismatch request;
intentional quality failures followed by exact repair; zero duplicate requests.

**Code map:** [Airflow DAG](../airflow/banking_dags.py),
[reconciliation](../banking/reconcile.py),
[request identity/evidence](../banking/operations.py),
[queue migration](../sql/002_operations.sql),
[M2 runbook](M2.md).

## 5. M3 — Investigate an exception (Applied AI)

Once a request exists, the next challenge is answering: *What do we actually
know, what policy applies, and what should be reviewed?*

### RAG backwards from the business problem

Suppose an analyst asks, "Why did the payment fail and what should I review?"
A language model is not automatically aware of the bank's actual data or
policy. We need real evidence and the right documents before generating text.

**RAG (retrieval-augmented generation)** retrieves relevant information rather
than asking an LLM to invent facts.

1. A small synthetic policy corpus contains current approved policy chunks,
   an expired policy and an unapproved attachment.
2. A learned Sentence Transformers MiniLM encoder (FastEmbed / ONNX Runtime)
   converts policy text and questions into 384-dimensional vectors.
3. Qdrant stores vectors and metadata. Cosine similarity finds related meaning.
4. BM25 provides complementary keyword ranking. Reciprocal-rank fusion combines
   the dense and lexical rankings.
5. Eligibility filters reject unapproved or date-inapplicable material before
   ranking. The assistant cites exact chunk IDs and policy versions.

**LangGraph** organizes execution as a graph, rather than a single chat prompt.
The graph uses bounded, explicit StructuredTools: read one payment's evidence
from the real synthetic databases, then retrieve eligible policy. The routing
and core assessment are deterministic, not unrestricted model control.

```mermaid
flowchart LR
    I["intake"] --> R["read_evidence"]
    R --> A["assess"]
    A --> P["retrieve_policy"]
    P -->|"eligible policy"| G["grounded"]
    P -->|"no reliable policy / evidence"| E["escalate"]
    G --> O["report"]
    E --> O
```

Pydantic validates the typed request/report. The report has outcome, original
and current evidence, citations, bounded recommendation, human-review flag
and (in M4) node traces. It never executes payments. A missing/insufficient
evidence path must not falsely infer a financial outcome.

For the repaired example, the outcome is `REPLICA_MATCHES_NOW`; for the
matching recorded failed payment it is `FAILED_PAYMENT_CONFIRMED`. Those
describe **database evidence**, not independent proof of ledger balances or
merchant receipt. The case explicitly requires human review.

### Why not just call ChatGPT for every transaction?

- Frequent paid model calls would add cost, latency and nondeterminism.
- A generated statement is not itself evidence.
- Many operations decisions can be expressed as typed deterministic checks.
- Retrieval and policy selection can be tested separately.

The core graph runs with learned retrieval and no paid calls. A separate
optional live OpenAI call provides advisory text for one completed case. Its
structured outcome and citation IDs are checked; free-form text remains
unverified and is not persisted or acted upon. The owner actually passed this
optional live check with GPT-4o-mini (one call, no case modification).

### Durable queue and case storage

A worker claims a request using a PostgreSQL row lock (`FOR UPDATE SKIP LOCKED`)
and a time-limited **lease**. Think of a lease as a reservation: another worker
cannot process it until the reservation expires. The worker must still own the
lease when saving. It holds no database transaction open during retrieval.

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> PROCESSING: claim
    PROCESSING --> REVIEW_REQUIRED: atomic case save + status change
    PROCESSING --> PROCESSING: abandoned lease expires then reclaimed
    PROCESSING --> PENDING: retryable failure
    PROCESSING --> ERROR: retry limit exhausted
```

If the worker stops after the claim, it can be reclaimed after expiration.
If the old worker comes back late, its expired claim cannot overwrite the
result. The one-case-per-request primary key plus atomically committed queue
transition prevents a duplicate case. Retrying the graph re-reads evidence;
there is no LangGraph checkpoint store for resuming individual graph nodes.

The separate FastAPI case service reads stored cases via GET endpoints. It does
not provide payment or case-approval write endpoints.

Owner M3 test: ten durable review cases, zero duplicates; eight independent
retrieval questions, eight relevant hits in the top four and MRR@4 of 0.7917;
adversarial/expired policies excluded; historical and financial evidence
unchanged. These are small synthetic regression results, not accuracy estimates
for a real bank.

**Code map:** [worker](../banking/investigation/worker.py),
[lease storage](../banking/investigation/storage.py),
[schemas](../banking/investigation/schemas.py),
[LangGraph](../banking/investigation/graph.py),
[read-only tool](../banking/investigation/evidence.py),
[retrieval](../banking/investigation/rag.py),
[policy corpus](../banking/investigation/policies.json),
[evaluation](../banking/investigation/evaluate.py),
[optional advisory](../banking/investigation/advisory.py),
[case API](../banking/investigation/api.py), [M3 runbook](M3.md).

## 6. M4 — Keep the system observable (Operations Engineering)

If a service reports "running", does that mean payment events are being copied,
investigations are finishing, or analysts can read cases? Not necessarily.

**Prometheus** scrapes metric endpoints and stores time-series measurements.
**Grafana** queries Prometheus to visualize them. This repository provisions
both the datasource and the 14-panel dashboard automatically.

| Measurement | What it tells you |
| --- | --- |
| CDC records / partition lag | Whether the stream is moving and how far behind it is |
| Queue state | How many requests are pending, leased, reviewed or in error |
| Expired leases / retries | Whether work became stuck or was recovered |
| Case counts | What durable outcomes were actually saved |
| API response counts and latency | Whether analysts can retrieve case reports |
| Graph node duration histogram | Which stage of the investigation is slow |
| Scrape and readiness state | Whether the service is reachable and ready |

Counters increment until a process restarts. Gauges describe the current value;
queue/case gauges come from the database and survive process restarts. A
histogram groups measured durations into buckets; the dashboard can estimate
p95 latency. Log messages and stored case traces preserve context on individual
requests, while time-series labels deliberately exclude unique payment IDs.

The graph also records the actual stage timings inside the persisted case.
A successful reviewed route typically has six spans, making it possible to
understand the sequence of work. This is application-level tracing, not a
claim of an OpenTelemetry/Langfuse instrumentation stack.

M4 actually killed a worker after claiming a request without editing the lease
timestamp. A replacement waited for natural expiry and completed the case.
The owner verified 64 CDC records, three live Prometheus scrape targets, ten
durable cases, one recovered lease, 60 traces, zero duplicates, and all 14
Grafana panels plus a successful real datasource query. Cleanup was reported.

**Code map:** [telemetry](../banking/investigation/telemetry.py),
[monitoring config](../monitoring/prometheus.yml),
[Grafana dashboard](../monitoring/grafana/dashboards/banking.json),
[M4 acceptance](../banking/investigation/m4_acceptance.py),
[M4 runbook](M4.md).

## 7. M5 — Deploy and replace API replicas (Platform Engineering)

**Status: owner-verified PASS, cleanup PASS.** The first two owner runs stopped at image import, before banking Deployments were created. After the platform-specific image repair, the third run passed every gate. See [failure evidence](../reports/m5-image-import-failure.json), [successful owner acceptance](../reports/m5-user-acceptance.json), and the [M5 runbook](M5.md).

Docker packages a process and its dependencies as an image. A running instance
is a container. Docker Compose starts several related containers on a local
network. Kubernetes is a controller that manages desired workloads: it can
replace a failed replica and gradually move a Deployment to a new release.

kind runs Kubernetes itself inside a Docker container. Images in Docker
Desktop's host image store and images inside kind's containerd node are not the
same store. The initial M5 failure was a transport issue between those two
stores, not a failed payment or AI workflow. The repaired loader uses a
platform-specific image archive, inspects each tag inside the node, and
provides targeted fallbacks. It does not change Docker's global configuration.

The core Kubernetes topology uses separate source/target PostgreSQL, Redpanda,
Debezium, source API, Qdrant, tool pod, CDC consumer and investigation worker.
Local PVCs store database, broker, vector and model-cache state. Kubernetes
Secrets supply temporary synthetic credentials; ConfigMaps carry SQL init
scripts. The read-only case API has three replicas sharing one database.
ClusterIP Service routing is stable even as individual Pod IPs change.

```mermaid
flowchart TD
    CLIENT["Analyst / test client"] --> S["Stable ClusterIP Service"]
    S --> A["API Pod 1"]
    S --> B["API Pod 2"]
    S --> C["API Pod 3"]
    A --> D["Shared case database / PVC"]
    B --> D
    C --> D
```

**Readiness** means the Pod can serve requests (it can read its case table).
**Liveness** checks whether the HTTP process itself is alive. If the database
goes away, the API should stop receiving traffic, not be killed endlessly
because a dependent service is down.

The completed M5 acceptance verified the following with actual deployment state:

- Three healthy replicas expose the same real case; Service routing reaches all.
- A deleted Pod gets a new identity and the remaining replicas continue serving.
- Two distinct image releases (same business code, different release metadata)
  are rolled out with `maxUnavailable: 0`, `maxSurge: 1`.
- A deliberately bad readiness path leaves the new surge Pod unready and excluded
  from Service endpoints while the three healthy replicas remain.
- Rollback restores the original image and Service identity.
- A continuous in-cluster client reads the same case across transitions and
  requires zero observed errors; final financial/CDC, queue and case snapshots
  must match exactly.

This is a single-node learning deployment—not a production high-availability
system. The databases and broker are single-instance and the local PVCs are
not protected against node loss. The owner verified all seven images, 64 tests, three Ready API replicas throughout the deployment phases, pod replacement, distinct image rollout, failed-readiness exclusion and rollback to the original image. The continuous client completed 283 reads in 74.78 seconds with zero errors, the same case fingerprint, ten unique cases, unchanged financial/CDC state, and scoped cleanup. These are measured results for the local test only.

**Code map:** [Kubernetes manifests](../k8s),
[image transport](../scripts/m5_images.sh),
[M5 integration](../scripts/m5_integration.sh),
[controller/resource gate](../scripts/m5_kube_gate.py),
[continuous HTTP probe](../banking/investigation/m5_acceptance.py),
[M5 GitHub Actions workflow](../.github/workflows/m5-kubernetes.yml).

## 8. Quick technology glossary: which problem does each solve?

| Tool | Category | Why it belongs here |
| --- | --- | --- |
| Python / SQL | Software + data | Implement APIs, events, comparison, transformation and tests |
| PostgreSQL | Databases | Store actual payments, replica state, receipts, queue and cases |
| Debezium | CDC | Read committed changes from the database log |
| Kafka protocol / Redpanda | Streaming | Durable keyed event transport and consumer offsets |
| dbt | Transformation | SQL dependencies, curated views and data tests |
| Airflow | Orchestration | Schedule, retry and audit reconciliation tasks |
| LangGraph / StructuredTools | Applied AI | Bounded investigation control flow and explicit evidence tools |
| FastEmbed / MiniLM / ONNX | Embeddings | Learned local semantic representations on CPU |
| Qdrant + BM25 | Retrieval | Vector search paired with lexical search |
| Pydantic | Contracts | Validate typed evidence, requests and cases |
| OpenAI API | Optional generative AI | Tested single advisory call; does not change cases |
| FastAPI + Uvicorn | Serving | HTTP endpoints for synthetic source writes and case reads |
| Prometheus + Grafana | Observability | Collect live metrics and dashboard them |
| Docker + Compose | Local runtime | Repeatable isolated service environments |
| Kubernetes / kind | Deployment | Desired replicas, readiness, replacement and rollback (M5 verified) |
| GitHub Actions | CI | Existing regression/integration pipeline; optional manual M5 workflow |

## 9. How to prove the system works yourself

Use the `intelligent-operations-v0.2` branch, WSL and Docker Desktop. Each
script creates its own scoped environment and removes only its test resources
by default. Run the milestones individually; you do not need to keep five
stacks running. With `KEEP_STACK=1`, follow the exact printed cleanup command.

| Milestone | Command | Actual result so far |
| --- | --- | --- |
| M1 | `bash scripts/integration.sh` | [Owner PASS](../reports/m1-user-acceptance.json) |
| M2 | `bash scripts/m2_integration.sh` | [Owner PASS](../reports/m2-user-acceptance.json) |
| M3 | `bash scripts/m3_integration.sh` | [Owner PASS + separate live advisory](../reports/m3-user-acceptance.json) |
| M4 | `KEEP_STACK=1 bash scripts/m4_integration.sh` | [Owner PASS + Grafana checked](../reports/m4-user-acceptance.json) |
| M5 | `bash scripts/m5_integration.sh` | [Owner PASS + cleanup](../reports/m5-user-acceptance.json) |

M5 should print seven `M5_IMAGE_READY=...` lines and `M5_IMAGES_READY=7`
before starting the workload. Those markers prove image readiness only.
The separate `M5_ACCEPTANCE` JSON must indicate PASS before marking the
Kubernetes milestone complete. The final default cleanup marker is separate.

## 10. What is deliberately not being claimed?

- These are synthetic portfolio-scale workflows and cases; no real bank or
  customer data, real settlement, production scale or uptime SLA.
- At-least-once CDC with idempotent effects, not distributed exactly-once
  semantics. The two database reads are not one atomic distributed snapshot.
- An agent with bounded tools and deterministic evidence assessment, not
  an autonomous agent that can execute financial actions.
- Small retrieval regression results, not a production-wide AI accuracy
  benchmark. No model training is claimed.
- Verified M1–M4 local Compose operations and M5 actual local Kubernetes deployment; no production HA or SLA claim.
- No AWS services were required for this project.

For formal details consult [architecture](ARCHITECTURE.md), [evidence](EVIDENCE.md),
and the individual milestone runbooks. The best interview explanation is to
start with the business exception, trace one payment through the pipeline,
and describe which failure boundaries were actually tested.
