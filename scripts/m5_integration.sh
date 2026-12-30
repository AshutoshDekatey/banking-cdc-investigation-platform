#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
for cli in docker kind kubectl python3; do
    command -v "$cli" >/dev/null || { echo "M5 needs $cli in WSL (Docker Desktop running)." >&2; exit 1; }
done
docker info >/dev/null
docker buildx version >/dev/null || { echo "M5 requires Docker Buildx (included with current Docker Desktop)." >&2; exit 1; }
export KIND_EXPERIMENTAL_PROVIDER=docker
tag="$(date +%s)-$$"
cluster="banking-m5-$tag"
work=$(mktemp -d "${TMPDIR:-/tmp}/$cluster.XXXXXX")
cfg="$work/kubeconfig"
core_image="banking-m5-core:$tag"
api_r1="banking-m5-investigation:$tag-r1"
api_r2="banking-m5-investigation:$tag-r2"
monitor_pid=""
created=0
phase=cluster-setup
source scripts/m5_images.sh
k() { kubectl --kubeconfig "$cfg" --context "kind-$cluster" --namespace banking "$@"; }
tools() { k exec deploy/tools -- "$@"; }
finish() {
    local code=$?
    trap - EXIT INT TERM
    if [[ -n "$monitor_pid" ]]; then
        tools touch /tmp/m5-monitor-stop >/dev/null 2>&1 || true
        kill "$monitor_pid" 2>/dev/null || true
        wait "$monitor_pid" 2>/dev/null || true
    fi
    if ((code != 0 && created == 1)); then
        echo "M5 failed at phase=$phase; scoped Kubernetes diagnostics:" >&2
        k get pods,deploy,svc,pvc -o wide >&2 || true
        k get events --sort-by=.lastTimestamp | tail -30 >&2 || true
        if [[ "$phase" == workloads ]]; then
            for d in agent-worker consumer connect case-api; do
                if k get deploy "$d" >/dev/null 2>&1; then k logs deploy/"$d" --tail=35 >&2 || true; fi
            done
        fi
        [[ ! -f "$work/traffic.json" ]] || cat "$work/traffic.json" >&2
    fi
    if [[ "${KEEP_STACK:-0}" == 1 && "$created" == 1 ]]; then
        echo "Cluster retained: $cluster"
        printf 'Inspect: kubectl --kubeconfig %q -n banking get pods,svc\n' "$cfg"
        printf 'Cleanup: KUBECONFIG=%q kind delete cluster --name %q\n' "$cfg" "$cluster"
        printf 'Remove test image tags: docker image rm %q %q %q\n' "$core_image" "$api_r1" "$api_r2"
        printf 'Remove test files after cleanup: rm -rf -- %q\n' "$work"
    else
        if ((created == 1)); then
            if KUBECONFIG="$cfg" kind delete cluster --name "$cluster" &&
               remaining=$(kind get clusters) && ! grep -Fxq "$cluster" <<< "$remaining"; then
                echo "M5_CLEANUP=PASS (isolated kind cluster deleted)"
            else
                printf 'Cleanup failed; retry: KUBECONFIG=%q kind delete cluster --name %q\n' "$cfg" "$cluster" >&2
                exit 1
            fi
        fi
        docker image rm "$core_image" "$api_r1" "$api_r2" >/dev/null 2>&1 || true
        rm -rf -- "$work"
    fi
    exit "$code"
}
if kind get clusters | grep -Fxq "$cluster"; then
    echo "Refusing to reuse an existing cluster named $cluster" >&2; exit 1
fi
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
echo "M5: isolated kind cluster $cluster; no changes to the default kubeconfig"
# Explicit isolated kubeconfig; do not switch the user's existing context.
created=1
kind create cluster --name "$cluster" --kubeconfig "$cfg" --wait 180s
chmod 600 "$cfg"
k create namespace banking
k get storageclass
# Discover the actual platform from the isolated node, not from the WSL host.
# Build single-platform local images without extra attestation manifests.
phase=image-import
node=$(k get nodes -o jsonpath='{.items[0].metadata.name}')
platform=$(k get node "$node" -o jsonpath='{.status.nodeInfo.operatingSystem}/{.status.nodeInfo.architecture}')
[[ "$node" == "$cluster-control-plane" && "$platform" =~ ^linux/(amd64|arm64)$ ]]
echo "M5_NODE_PLATFORM=$platform"
third_party=(postgres:16.9 redpandadata/redpanda:v24.3.18 quay.io/debezium/connect:3.1.2.Final qdrant/qdrant:v1.14.1)
# Import separately to isolate the exact failing tag. A platform-filtered
# archive also avoids transferring a multi-architecture index as a whole.
for image in "${third_party[@]}"; do
    if docker image inspect "$image" >/dev/null 2>&1 ||
       docker pull --platform "$platform" "$image"; then
        m5_load_image "$cluster" "$node" "$platform" "$image" "$work/image.tar" registry
    else
        # Even if a host pull fails, the isolated node may have registry access.
        echo "M5_IMAGE_FALLBACK=$image via=node-registry-pull" >&2
        ref=$(m5_cri_ref "$image")
        docker exec "$node" crictl pull "$ref"
        docker exec "$node" crictl inspecti "$ref" >/dev/null
        echo "M5_IMAGE_READY=$image via=node-registry-pull"
    fi
done
docker buildx build --load --platform "$platform" --provenance=false --sbom=false -t "$core_image" .
docker buildx build --load --platform "$platform" --provenance=false --sbom=false -f investigation/Dockerfile --build-arg BANKING_RELEASE=m5-r1 -t "$api_r1" .
docker buildx build --load --platform "$platform" --provenance=false --sbom=false -f investigation/Dockerfile --build-arg BANKING_RELEASE=m5-r2 -t "$api_r2" .
[[ "$(docker image inspect --format '{{.Id}}' "$api_r1")" != "$(docker image inspect --format '{{.Id}}' "$api_r2")" ]]
m5_local() {
    local image=$1
    shift
    if ! m5_load_image "$cluster" "$node" "$platform" "$image" "$work/image.tar" local; then
        m5_load_direct_build "$cluster" "$node" "$platform" "$image" "$work/image.tar" "$@"
    fi
}
m5_local "$core_image"
m5_local "$api_r1" -f investigation/Dockerfile --build-arg BANKING_RELEASE=m5-r1
m5_local "$api_r2" -f investigation/Dockerfile --build-arg BANKING_RELEASE=m5-r2
echo "M5_IMAGES_READY=7"
phase=workloads

# All database passwords are generated for this temporary synthetic cluster.
# Do not import or print .env or any real credentials.
k create secret generic banking-db \
    --from-literal=SOURCE_PASSWORD="$(python3 -c 'import secrets;print(secrets.token_hex(16))')" \
    --from-literal=TARGET_PASSWORD="$(python3 -c 'import secrets;print(secrets.token_hex(16))')"
k create configmap source-schema --from-file=sql/001_source.sql
k create configmap target-schema --from-file=sql/001_target.sql --from-file=sql/002_operations.sql --from-file=sql/003_investigations.sql
apply() { sed "s/RUN_TAG/$tag/g" "$1" | k apply -f -; }
wait_dep() { k rollout status deployment/"$1" --timeout="${2:-360s}"; }

echo "M5: local persistent database volumes and live Kafka/Debezium services"
apply k8s/01-data.yaml
wait_dep source
wait_dep target
apply k8s/02-streaming.yaml
for d in broker connect api qdrant tools; do wait_dep "$d" 420s; done
tools env BANKING_TEST_SQL=1 python -m pytest -q
retrieval=$(tools python -m banking.investigation.worker evaluate | tee /dev/stderr | sed -n 's/^M3_RETRIEVAL=//p')
[[ -n "$retrieval" ]]
tools python -m banking.bootstrap
apply k8s/03-consumer.yaml
wait_dep consumer
tools python -m banking.generate create --count 30 --seed 82
tools python -m banking.generate mutate --count 30 --seed 82
tools python -m banking.verify state
tools python -m banking.verify offsets
tools python -m banking.reconcile --enqueue --strict
missing_id=$(k exec deploy/target -- psql -U bank -d target -v ON_ERROR_STOP=1 -Atq -c \
    "DELETE FROM ingest.transaction_state WHERE transaction_id=(SELECT min(transaction_id::text)::uuid FROM ingest.transaction_state WHERE NOT deleted AND status='settled') RETURNING transaction_id")
[[ "$missing_id" =~ ^[0-9a-f-]{36}$ ]]
if tools python -m banking.reconcile --enqueue --strict; then
    echo "Expected missing-replica mismatch" >&2; exit 1
fi
tools python -m banking.reconcile --backfill --enqueue --strict
snap() { tools python -m banking.investigation.acceptance snapshot; }
snap > "$work/before.json"

echo "M5: actual LangGraph investigation worker and ten durable cases"
apply k8s/04-worker.yaml
wait_dep agent-worker 420s
for attempt in {1..120}; do
    state=$(k exec deploy/target -- psql -U bank -d target -Atq -c "SELECT count(*) FILTER (WHERE state='REVIEW_REQUIRED'),count(*) FILTER (WHERE state='ERROR') FROM ops.investigation_requests")
    [[ "$state" == "10|0" ]] && break
    if [[ "$state" != *"|0" ]]; then echo "Worker exhausted retries: $state" >&2; exit 1; fi
    sleep 3
done
[[ "$state" == "10|0" ]]
snap > "$work/after.json"
case_id=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["case_ids"][0])' "$work/after.json")
url="http://case-api:8001"

# Capture observed Deployment, Pod, Service and EndpointSlice states. Wait
# until controller status and endpoints converge, not just until pods exist.
observe() {
    local phase=$1 image=$2 flag="${3:-}"
    local -a opts=()
    [[ "$flag" != blocked ]] || opts+=(--blocked)
    for attempt in {1..90}; do
        k get deploy case-api -o json > "$work/deploy.json"
        k get pods -l app=case-api -o json > "$work/pods.json"
        k get endpointslices -l kubernetes.io/service-name=case-api -o json > "$work/slices.json"
        k get svc case-api -o json > "$work/service.json"
        if python3 scripts/m5_kube_gate.py capture "$work/deploy.json" "$work/pods.json" "$work/slices.json" "$work/service.json" "$image" "${opts[@]}" > "$work/$phase.json" 2> "$work/capture-error"; then
            echo "M5_PHASE=$phase"
            cat "$work/$phase.json"
            return
        fi
        sleep 2
    done
    cat "$work/capture-error" >&2
    return 1
}
field() { python3 -c 'import json,sys;v=json.load(open(sys.argv[1]));print(v[sys.argv[2]])' "$work/$1.json" "$2"; }
probe() {
    local phase=$1 release=$2
    local names
    names=$(python3 -c 'import json,sys;print(",".join(sorted(json.load(open(sys.argv[1]))["ready_pods"])))' "$work/$phase.json")
    local -a opts=()
    [[ -z "${digest:-}" ]] || opts+=(--fingerprint "$digest")
    tools python -m banking.investigation.m5_acceptance probe "$url" "$case_id" "$release" "$names" "${opts[@]}" > "$work/$phase-probe.json"
    cat "$work/$phase-probe.json"
}
echo "M5: create a three-replica versioned read-only case API"
apply k8s/05-case-api.yaml
wait_dep case-api
observe initial "$api_r1"
probe initial m5-r1
digest=$(field initial-probe case_fingerprint)
rev1=$(field initial revision)
# A separate in-cluster client repeatedly reads the same real case during
# every change. Its traffic is never directed at individual pods except for
# the explicitly isolated bad-readiness inspection below.
tools python -m banking.investigation.m5_acceptance monitor "$url" "$case_id" "$digest" /tmp/m5-monitor-ready /tmp/m5-monitor-stop > "$work/traffic.json" &
monitor_pid=$!
for attempt in {1..60}; do
    if tools test -f /tmp/m5-monitor-ready; then break; fi
    kill -0 "$monitor_pid"
    sleep 1
done
tools test -f /tmp/m5-monitor-ready

echo "M5: delete one actual API pod and verify a new UID replaces it"
victim=$(python3 -c 'import json,sys;print(sorted(json.load(open(sys.argv[1]))["ready_pods"])[0])' "$work/initial.json")
k get pod "$victim" -o jsonpath='{.metadata.uid}' > "$work/deleted_uid"
k delete pod "$victim" --wait=true --timeout=120s
wait_dep case-api
observe recovered "$api_r1"
probe recovered m5-r1

echo "M5: rolling deployment of the distinct r2 image with zero unavailable replicas"
k set image deployment/case-api case-api="$api_r2"
wait_dep case-api
observe updated "$api_r2"
probe updated m5-r2

echo "M5: intentionally create an unready revision, verify Service excludes it"
k patch deployment/case-api --type=json -p '[{"op":"replace","path":"/spec/template/spec/containers/0/readinessProbe/httpGet/path","value":"/not-ready-m5-drill"}]'
observe blocked "$api_r2" blocked
blocked_pod=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["blocked_pod"]["name"])' "$work/blocked.json")
blocked_ip=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["blocked_pod"]["ip"])' "$work/blocked.json")
tools python -m banking.investigation.m5_acceptance blocked "http://$blocked_ip:8001" "$blocked_pod" m5-r2 > "$work/blocked_http.json"
if k rollout status deployment/case-api --timeout=15s > "$work/blocked-rollout.log" 2>&1; then
    echo "Bad-readiness revision unexpectedly completed" >&2; exit 1
fi
cat "$work/blocked-rollout.log"
grep -Eqi 'timed out|deadline exceeded' "$work/blocked-rollout.log"
echo true > "$work/blocked_timeout"
probe blocked m5-r2

echo "M5: rollback to the original release revision and verify all three endpoints"
k rollout undo deployment/case-api --to-revision="$rev1"
wait_dep case-api
observe rolled_back "$api_r1"
probe rolled_back m5-r1
tools touch /tmp/m5-monitor-stop
wait "$monitor_pid"
monitor_pid=""
cat "$work/traffic.json"

echo "M5: final exact financial/CDC and investigation evidence smoke test"
tools python -m banking.reconcile --enqueue --strict
tools python -m banking.verify state
tools python -m banking.verify offsets
snap > "$work/final.json"
api=$(tools python -m banking.investigation.acceptance api "$url")
tools python -m banking.investigation.acceptance report "$(cat "$work/before.json")" "$(cat "$work/after.json")" "$(cat "$work/final.json")" "$retrieval" "$api" | sed -n 's/^M3_ACCEPTANCE=//p' > "$work/core.json"
python3 scripts/m5_kube_gate.py report "$work"
echo "PASS: live Kubernetes CDC and RAG, three replicas, service routing, pod recovery, rolling update, failed readiness exclusion, rollback and unchanged case/financial state"
