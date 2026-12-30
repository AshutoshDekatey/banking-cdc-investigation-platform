#!/usr/bin/env bash
set -euo pipefail
[[ -f .env ]] || cp .env.example .env
project="banking-m3-it-$$"
export M3_EMBEDDER="${M3_EMBEDDER:-learned}"
if [[ "${M3_LIVE:-0}" == 1 ]]; then
    : "${OPENAI_API_KEY:?Set OPENAI_API_KEY locally for the optional live call}"
    : "${OPENAI_MODEL:?Set OPENAI_MODEL to an accessible chat model}"
fi
dc() { docker compose -p "$project" -f compose.yaml -f compose.m3-test.yaml --profile investigation "$@"; }
finish() {
    local code=$?
    trap - EXIT
    if (( code != 0 )); then dc logs --tail=60 agent-worker agent-api api consumer connect qdrant >&2 || true; fi
    if [[ "${KEEP_STACK:-0}" == 1 ]]; then
        echo "Stack retained. Remove it with docker compose -p $project -f compose.yaml -f compose.m3-test.yaml --profile investigation down --volumes"
    else
        dc down --volumes --remove-orphans || code=1
    fi
    exit "$code"
}
dc config --quiet
trap finish EXIT
echo "M3: isolated project $project (no published host ports); encoder=$M3_EMBEDDER"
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

echo "M3: preparing live CDC evidence and the verified M2 queue contract"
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
snap() { dc run --rm --no-deps -T agent-worker python -m banking.investigation.acceptance snapshot; }
before=$(snap)

echo "M3: starting the worker; queued requests are picked up automatically"
dc up -d --no-build agent-worker
for attempt in {1..120}; do
    status=$(dc exec -T target psql -U bank -d target -Atq -c "SELECT count(*) FILTER (WHERE state='REVIEW_REQUIRED'),count(*) FILTER (WHERE state='ERROR') FROM ops.investigation_requests")
    if [[ "$status" == "10|0" ]]; then break; fi
    if [[ "$status" != *"|0" ]]; then
        echo "Investigation worker exhausted retries ($status)" >&2; exit 1
    fi
    if ! dc ps --status running --services | grep -qx agent-worker; then
        echo "Investigation worker stopped" >&2; exit 1
    fi
    sleep 5
done
[[ "$status" == "10|0" ]]
after=$(snap)
dc run --rm -T tools python -m banking.reconcile --enqueue --strict
repeated=$(snap)
dc up -d --no-build --wait --wait-timeout 120 agent-api
api=$(dc run --rm --no-deps -T agent-worker python -m banking.investigation.acceptance api http://agent-api:8001)
dc run --rm --no-deps -T agent-worker python -m banking.investigation.acceptance report "$before" "$after" "$repeated" "$retrieval" "$api"
echo "PASS: queued cases, grounded retrieval, replica repair history, idempotency, read-only API"

if [[ "${M3_LIVE:-0}" == 1 ]]; then
    echo "M3: optional one live API call (advisory only)"
    dc run --rm --no-deps -T -e OPENAI_API_KEY -e OPENAI_MODEL agent-worker python -m banking.investigation.advisory --allow-live
fi
