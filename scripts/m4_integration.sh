#!/usr/bin/env bash
set -euo pipefail
[[ -f .env ]] || cp .env.example .env
project="banking-m4-it-$$"
export M3_EMBEDDER=learned
export M3_MODEL_LOCAL_ONLY=0
# Local synthetic dashboard authentication; honors an existing .env value.
export GRAFANA_PASSWORD="${GRAFANA_PASSWORD:-$(sed -n 's/^GRAFANA_PASSWORD=//p' .env | head -n 1)}"
export GRAFANA_PASSWORD="${GRAFANA_PASSWORD:-local_grafana_only}"
dc() { docker compose -p "$project" -f compose.yaml -f compose.m3-test.yaml -f compose.m4-test.yaml --profile investigation --profile observability "$@"; }
crash_container=""
finish() {
    local code=$?
    trap - EXIT
    if [[ -n "$crash_container" ]]; then docker rm -f "$crash_container" >/dev/null 2>&1 || true; fi
    if (( code != 0 )); then dc logs --tail=60 agent-worker agent-api api consumer connect qdrant prometheus grafana >&2 || true; fi
    if [[ "${KEEP_STACK:-0}" == 1 ]]; then
        if address=$(dc port grafana 3000 2>/dev/null); then echo "Grafana: http://$address/d/banking-operations"; fi
        echo "Stack retained. Remove it with docker compose -p $project -f compose.yaml -f compose.m3-test.yaml -f compose.m4-test.yaml --profile investigation --profile observability down --volumes"
    else
        dc down --volumes --remove-orphans || code=1
    fi
    exit "$code"
}
dc config --quiet
trap finish EXIT
echo "M4: isolated project $project (only Grafana uses an ephemeral local port); encoder=$M3_EMBEDDER"
dc up -d --wait source target qdrant
dc run --rm --build --no-deps -T -e BANKING_TEST_SQL=1 agent-worker python -m pytest -q

# Wait for Qdrant before indexing. Preload learned model before other services
# to reduce peak resource usage. The scoped model cache is shared with worker.
dc run --rm --no-deps -T agent-worker python -c "
import time
from urllib.request import urlopen
for i in range(60):
    try:
        urlopen('http://qdrant:6333/',timeout=2).close()
        break
    except OSError: time.sleep(2)
else: raise RuntimeError('Qdrant did not start')"
retrieval=$(dc run --rm --no-deps -T agent-worker python -m banking.investigation.worker evaluate | tee /dev/stderr | sed -n 's/^M3_RETRIEVAL=//p')
[[ -n "$retrieval" ]]
# Recovery must not depend on internet access after model preload.
export M3_MODEL_LOCAL_ONLY=1

echo "M4: preparing live CDC evidence and the verified M2 queue contract"
dc up -d --build --wait --wait-timeout 240 api broker connect
dc run --rm bootstrap
dc up -d --wait --wait-timeout 180 consumer
dc run --rm -T tools python -m banking.generate create --count 30 --seed 82
dc run --rm -T tools python -m banking.generate mutate --count 30 --seed 82
dc run --rm -T tools python -m banking.verify state
dc run --rm -T tools python -m banking.verify offsets
# This calls the same reconciliation function as the M2 DAG, without rerunning
# Airflow's scheduler; M2 already verified that scheduler independently.
dc run --rm -T tools python -m banking.reconcile --enqueue --strict
missing_id=$(dc exec -T target psql -U bank -d target -v ON_ERROR_STOP=1 -Atq -c \
    "DELETE FROM ingest.transaction_state WHERE transaction_id=(SELECT min(transaction_id::text)::uuid FROM ingest.transaction_state WHERE NOT deleted AND status='settled') RETURNING transaction_id")
[[ "$missing_id" =~ ^[0-9a-f-]{36}$ ]]
if dc run --rm -T tools python -m banking.reconcile --enqueue --strict; then
    echo "Expected missing-replica mismatch" >&2; exit 1
fi
count=$(dc exec -T target psql -U bank -d target -Atq -c "SELECT count(*) FROM ops.investigation_requests WHERE kind='RECONCILIATION_MISMATCH' AND transaction_id='$missing_id'")
[[ "$count" == 1 ]]
dc run --rm -T tools python -m banking.reconcile --backfill --enqueue --strict
snap() { dc run --rm --no-deps -T agent-worker python -m banking.investigation.m4_acceptance snapshot; }
before=$(snap)


echo "M4: start the case API, Prometheus and provisioned Grafana"
dc up -d --no-build --wait --wait-timeout 120 agent-api
dc up -d prometheus grafana
check() { dc run --rm --no-deps -T -e GRAFANA_PASSWORD agent-worker python -m banking.investigation.m4_acceptance "$@"; }
check queue PENDING 10

echo "M4: deliberately interrupt a worker holding one database lease"
# A one-off worker has no service restart policy. It never completes its first
# claim, and only this test-created container is explicitly killed.
crash_name="$project-crash"
dc run -d --name "$crash_name" --no-deps agent-worker python -m banking.investigation.worker watch --lease-seconds 40 --pause-after-claim
crash_container="$crash_name"
docker update --restart=no "$crash_container" >/dev/null
crashed_key=""
for attempt in {1..120}; do
    crashed_key=$(dc exec -T target psql -U bank -d target -Atq -c "SELECT request_key FROM ops.investigation_requests WHERE state='PROCESSING' AND attempts=1")
    if [[ "$crashed_key" =~ ^[0-9a-f]{64}$ ]]; then break; fi
    if [[ "$(docker inspect --format '{{.State.Running}}' "$crash_container")" != true ]]; then
        docker logs "$crash_container" >&2; exit 1
    fi
    sleep 2
done
[[ "$crashed_key" =~ ^[0-9a-f]{64}$ ]]
check queue PROCESSING 1
docker kill --signal KILL "$crash_container"
[[ "$(docker inspect --format '{{.State.ExitCode}}' "$crash_container")" == 137 ]]
# Verify no completion from the killed worker. Its lease must remain intact
# until the watchdog reclaims it.
[[ "$(dc exec -T target psql -U bank -d target -Atq -c "SELECT state||'|'||attempts FROM ops.investigation_requests WHERE request_key='$crashed_key'")" == "PROCESSING|1" ]]
[[ "$(dc exec -T target psql -U bank -d target -Atq -c "SELECT count(*) FROM ops.investigation_cases")" == 0 ]]
docker rm "$crash_container"
crash_container=""
echo "M4_WORKER_KILLED=$crashed_key"

echo "M4: restart normal worker and let expired lease recover naturally"
dc up -d --no-build agent-worker
for attempt in {1..120}; do
    status=$(dc exec -T target psql -U bank -d target -Atq -c "SELECT count(*) FILTER (WHERE state='REVIEW_REQUIRED'),count(*) FILTER (WHERE state='ERROR') FROM ops.investigation_requests")
    if [[ "$status" == "10|0" ]]; then break; fi
    if [[ "$status" != *"|0" ]]; then
        echo "Investigation worker exhausted retries ($status)" >&2; exit 1
    fi
    sleep 5
done
[[ "$status" == "10|0" ]]
after=$(snap)
dc run --rm -T tools python -m banking.reconcile --enqueue --strict
repeated=$(snap)
api=$(dc run --rm --no-deps -T agent-worker python -m banking.investigation.acceptance api http://agent-api:8001)
check report "$before" "$after" "$repeated" "$retrieval" "$api" "$crashed_key"
echo "PASS: killed worker, expired lease recovery, exact state, durable traces, Prometheus and Grafana"
