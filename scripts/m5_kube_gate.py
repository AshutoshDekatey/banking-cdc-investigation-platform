"""Validate Kubernetes API observations and emit the final M5 gate; stdlib only."""
import argparse
import json
from pathlib import Path


def require(condition,message):
    if not condition:
        raise AssertionError(message)


def load(path):
    return json.loads(Path(path).read_text())


def is_ready(pod):
    return any(c.get("type")=="Ready" and c.get("status")=="True"
               for c in pod.get("status",{}).get("conditions",[]))


def capture(deployment,pods,slices,service,expected_image,blocked=False):
    spec,status=deployment["spec"],deployment.get("status",{})
    require(spec["replicas"]==3,"Wrong desired replica count")
    require(status.get("observedGeneration",0)>=deployment["metadata"]["generation"],"Deployment generation not observed yet")
    require(status.get("availableReplicas")==3,"Three available replicas required")
    require(spec["strategy"]["rollingUpdate"]=={"maxSurge":1,"maxUnavailable":0},"Unsafe rollout policy")
    active=[p for p in pods["items"] if not p["metadata"].get("deletionTimestamp")]
    ready=[p for p in active if is_ready(p)]
    require(len(ready)==3,"Exactly three Ready pods required")
    require(all(p["spec"]["containers"][0]["image"]==expected_image for p in ready),"Unexpected ready release")
    ready_map={p["metadata"]["name"]:p["metadata"]["uid"] for p in ready}
    require(len(ready_map)==3 and len(set(ready_map.values()))==3,"Duplicate pod identity")
    endpoints={e["targetRef"]["name"]:e["targetRef"]["uid"]
               for sl in slices["items"] for e in sl["endpoints"]
               if e.get("conditions",{}).get("ready") is True
               and e.get("conditions",{}).get("terminating") is not True}
    require(endpoints==ready_map,"Ready EndpointSlices do not match ready pods yet")
    image_ids={p["status"]["containerStatuses"][0]["imageID"] for p in ready}
    require(len(image_ids)==1 and all(image_ids),"Ready pods must use one non-empty immutable image ID")
    require(service["spec"]["type"]=="ClusterIP" and service["spec"]["clusterIP"] not in ("None",""),"Expected stable ClusterIP Service")
    require(service["spec"].get("publishNotReadyAddresses",False) is False,"Service must exclude unready pods")
    result={"ready_pods":ready_map,"ready_endpoints":endpoints,"image":expected_image,"image_id":next(iter(image_ids)),
            "service_uid":service["metadata"]["uid"],"cluster_ip":service["spec"]["clusterIP"],
            "revision":deployment["metadata"]["annotations"]["deployment.kubernetes.io/revision"],
            "available_replicas":status["availableReplicas"]}
    if blocked:
        require(len(active)==4 and status.get("updatedReplicas")==1,"Expected one unready surge pod")
        unready=[p for p in active if not is_ready(p)]
        require(len(unready)==1,"Expected one non-ready new pod")
        p=unready[0]
        c=p["spec"]["containers"][0]
        cs=p.get("status",{}).get("containerStatuses",[])
        require(c["readinessProbe"]["httpGet"]["path"]=="/not-ready-m5-drill","Wrong readiness drill")
        require(c["image"]==expected_image and cs and "running" in cs[0]["state"] and cs[0].get("started") is True,
                "Blocked pod has not started its live HTTP process")
        require(p["metadata"]["name"] not in endpoints,"Unready pod received a ready endpoint")
        result["blocked_pod"]={"name":p["metadata"]["name"],"uid":p["metadata"]["uid"],"ip":p["status"]["podIP"]}
    else:
        require(len(active)==3 and status.get("updatedReplicas")==3,"Rollout not fully completed")
        require(all(p["spec"]["containers"][0]["readinessProbe"]["httpGet"]["path"]=="/health" for p in ready),
                "Healthy readiness path not restored")
    return result


def final_gate(summary):
    initial,recovered,updated,blocked,rolled=[summary[p] for p in ("initial","recovered","updated","blocked","rolled_back")]
    phases=(initial,recovered,updated,blocked,rolled)
    require(all(x["available_replicas"]==3 and x["ready_pods"]==x["ready_endpoints"] for x in phases),"Phase routing invariant failed")
    require(len({(x["service_uid"],x["cluster_ip"]) for x in phases})==1,"Service replaced during deployment lifecycle")
    before=set(initial["ready_pods"].values())
    after=set(recovered["ready_pods"].values())
    require(summary["deleted_uid"] in before and before-after=={summary["deleted_uid"]} and len(after-before)==1,
            "Deleted pod was not replaced exactly once")
    require(initial["image_id"]==recovered["image_id"]==rolled["image_id"] and initial["image"]==rolled["image"],"Rollback did not restore original image")
    require(initial["image_id"]!=updated["image_id"] and initial["image"]!=updated["image"],"Rolling update did not use a distinct image")
    require(updated["image_id"]==blocked["image_id"] and updated["ready_pods"]==blocked["ready_pods"],"Bad readiness revision disrupted healthy replicas")
    require(len({initial["revision"],updated["revision"],blocked["revision"],rolled["revision"]})==4,"Deployment revisions did not advance")
    require(blocked["blocked_pod"]["name"] not in blocked["ready_pods"],"Unready pod was routed")
    require(summary["blocked_http"]=={"pod":blocked["blocked_pod"]["name"],"release":"m5-r2","liveness":200,"readiness_path":404},
            "Failed readiness path not verified directly")
    require(summary["blocked_rollout_timed_out"] is True,"Unready revision unexpectedly completed")
    probes=summary["probes"]
    expected_phases={"initial":initial,"recovered":recovered,"updated":updated,"blocked":blocked,"rolled_back":rolled}
    require(set(probes)==set(expected_phases),"Missing service routing probes")
    for key,phase in expected_phases.items():
        p=probes[key]
        require(p["release"]==("m5-r2" if key in ("updated","blocked") else "m5-r1") and
                set(p["pods"])==set(phase["ready_pods"]) and p["samples"]>=3 and
                set(p["per_pod"])==set(phase["ready_pods"]) and all(v>0 for v in p["per_pod"].values()) and
                sum(p["per_pod"].values())==p["samples"],"Real service probe failed")
    fingerprints={p["case_fingerprint"] for p in probes.values()}
    require(len(fingerprints)==1,"Case changed across rollouts")
    traffic=summary["traffic"]
    require(traffic["errors"]==0 and traffic["samples"]>=10 and traffic["case_fingerprint"] in fingerprints and
            set(traffic["success_by_release"])=={"m5-r1","m5-r2"} and
            sum(traffic["success_by_release"].values())==traffic["samples"] and
            sum(traffic["success_by_pod"].values())==traffic["samples"],
            "Continuous service traffic failed, changed data or missed a release")
    require(set(traffic["success_by_pod"])<=set().union(*(set(p["ready_pods"]) for p in phases)),
            "Continuous traffic observed a pod not captured as Ready")
    core=summary["core"]
    require(core["status"]=="PASS" and core["case_count"]==10 and core["live_llm_calls"]==0 and
            core["checks"]["duplicate_cases"]==0 and core["checks"]["review_required"]==10 and
            core["checks"]["payments_and_cdc_unchanged"] is True and
            core["checks"]["historical_evidence_unchanged"] is True and
            core["checks"]["repeated_trigger_unchanged"] is True and
            core["checks"]["read_only_api_verified"] is True and core["checks"]["citations_verified"] is True,
            "Final full pipeline acceptance failed")
    require(summary["same_snapshot_after_rollouts"] is True,"Persisted payments/CDC/queue/cases changed")
    return {"status":"PASS","checks":{"three_replicas":True,"service_routes_to_all_ready_pods":True,
            "pod_replaced":True,"rolling_update":True,"unready_pod_excluded":True,"rollback_restored_image":True,
            "stable_cluster_ip":True,"zero_probe_errors":True,"case_and_financial_state_unchanged":True},
            "core":core,"phases":{k:summary[k] for k in expected_phases},"probes":probes,
            "traffic":traffic,"deleted_uid":summary["deleted_uid"],"blocked_http":summary["blocked_http"],
            "blocked_rollout_timed_out":True,"state_fingerprint":core["state_fingerprint"],"live_llm_calls":0}


def main():
    p=argparse.ArgumentParser()
    sub=p.add_subparsers(dest="mode",required=True)
    c=sub.add_parser("capture")
    for name in ("deployment","pods","slices","service","image"): c.add_argument(name)
    c.add_argument("--blocked",action="store_true")
    f=sub.add_parser("report")
    f.add_argument("directory")
    a=p.parse_args()
    if a.mode=="capture":
        print(json.dumps(capture(load(a.deployment),load(a.pods),load(a.slices),load(a.service),a.image,a.blocked),sort_keys=True))
    else:
        d=Path(a.directory)
        summary={k:load(d/(k+".json")) for k in ("initial","recovered","updated","blocked","rolled_back","traffic","core","blocked_http")}
        summary["probes"]={k:load(d/(k+"-probe.json")) for k in ("initial","recovered","updated","blocked","rolled_back")}
        # All snapshots include identical source/replica, receipts, quarantine, queue and case identities/content.
        summary["same_snapshot_after_rollouts"]=load(d/"after.json")==load(d/"final.json")
        summary["deleted_uid"]=(d/"deleted_uid").read_text().strip()
        summary["blocked_rollout_timed_out"]=(d/"blocked_timeout").read_text().strip()=="true"
        print("M5_ACCEPTANCE="+json.dumps(final_gate(summary),sort_keys=True))


if __name__=="__main__":
    main()
