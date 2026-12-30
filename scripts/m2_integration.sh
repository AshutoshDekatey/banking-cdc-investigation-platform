#!/usr/bin/env bash
set -euo pipefail
[[ -f .env ]] || cp .env.example .env
project="banking-m2-it-$$"
# The real scheduler executes only manually triggered runs in this drill.
export BANKING_RECONCILIATION_SCHEDULE=manual
dc() { docker compose -p "$project" --profile orchestration "$@"; }
finish() {
    local code=$?
    trap - EXIT
    if (( code != 0 )); then
        dc logs --tail=80 airflow api consumer connect >&2 || true
    fi
    if [[ "${KEEP_STACK:-0}" == 1 ]]; then
        echo "Stack retained. Remove it with docker compose -p $project --profile orchestration down --volumes"
    else
        dc down --volumes --remove-orphans || code=1
    fi
    exit "$code"
}
trap finish EXIT

echo "M2: preparing isolated CDC workload ($project)"
dc up -d --wait source target
dc run --rm --build -T -e BANKING_TEST_SQL=1 tools python -m pytest -q
dc up -d --build --wait --wait-timeout 240 api broker connect
dc run --rm bootstrap
dc up -d --wait --wait-timeout 180 consumer
dc run --rm tools python -m banking.generate create --count 30 --seed 82
dc run --rm tools python -m banking.generate mutate --count 30 --seed 82
dc run --rm tools python -m banking.verify state
dc run --rm tools python -m banking.verify offsets

echo "M2: starting Airflow scheduler and metadata DB"
dc up -d --build --wait --wait-timeout 360 airflow
af() { dc exec -T airflow airflow "$@"; }
meta() { dc exec -T airflow-db psql -U airflow -d airflow -v ON_ERROR_STOP=1 -Atq -c "$1"; }
ready_dag() {
    local dag="$1"
    for attempt in {1..20}; do
        if af dags unpause "$dag"; then return 0; fi
        sleep 5
    done
    echo "DAG $dag was not available" >&2
    return 1
}
ready_dag banking_reconciliation
ready_dag banking_backfill

# Query the isolated metadata DB read-only. A deliberately failed quality task
# must be distinguished from infrastructure failures or an upstream task error.
run_dag() {
    local dag="$1" run="$2" expected="$3" state="" tasks="" want=""
    echo "M2: triggering $dag / $run; expecting $expected"
    af dags trigger --run-id "$run" "$dag"
    for attempt in {1..90}; do
        state=$(meta "SELECT state FROM dag_run WHERE dag_id='$dag' AND run_id='$run'")
        if [[ "$state" == success || "$state" == failed ]]; then break; fi
        sleep 4
    done
    if [[ "$state" != "$expected" ]]; then
        echo "Unexpected DAG state: $dag / $run: $state (expected $expected)" >&2
        return 1
    fi
    tasks=$(meta "SELECT string_agg(task_id || ':' || state, ',' ORDER BY task_id) FROM task_instance WHERE dag_id='$dag' AND run_id='$run'")
    want="check_quality:$expected,compare:success,report:success"
    if [[ "$tasks" != "$want" ]]; then
        echo "Unexpected task states: $tasks (expected $want)" >&2
        return 1
    fi
    echo "M2: $run → $state ($tasks)"
}
snap() { dc run --rm -T tools python -m banking.m2_acceptance snapshot; }

run_dag banking_reconciliation m2-healthy success
baseline=$(snap)

# Only touch a replica row on this disposable stack; source and CDC offsets
# remain unchanged. A settled transaction is not already a failed-payment case.
missing_id=$(dc exec -T target psql -U bank -d target -v ON_ERROR_STOP=1 -Atq -c \
    "DELETE FROM ingest.transaction_state WHERE transaction_id = (SELECT min(transaction_id::text)::uuid FROM ingest.transaction_state WHERE NOT deleted AND status='settled') RETURNING transaction_id")
[[ "$missing_id" =~ ^[0-9a-f-]{36}$ ]]
echo "M2: deliberately removed replica row $missing_id (source unchanged)"
run_dag banking_reconciliation m2-missing failed
fault=$(snap)
run_dag banking_reconciliation m2-missing-repeat failed
repeat=$(snap)

run_dag banking_backfill m2-repair success
repaired=$(snap)
run_dag banking_reconciliation m2-post-repair success
final=$(snap)
dc run --rm -T tools python -m banking.m2_acceptance report "$missing_id" \
    "$baseline" "$fault" "$repeat" "$repaired" "$final"
echo "PASS: Airflow scheduler, failed-payment cases, mismatch detection, duplicate-safe queue, exact repair"
