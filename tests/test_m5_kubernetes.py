import copy
from pathlib import Path

import pytest

from scripts.m5_kube_gate import capture, final_gate
from banking.investigation import m5_acceptance


def pod(name,uid,image,image_id,ready=True,bad=False):
    return {"metadata":{"name":name,"uid":uid},
            "spec":{"containers":[{"image":image,"readinessProbe":{"httpGet":{"path":"/not-ready-m5-drill" if bad else "/health"}}}]},
            "status":{"conditions":[{"type":"Ready","status":"True" if ready else "False"}],
                      "podIP":"10.244.0.7","containerStatuses":[{"imageID":image_id,"started":True,"state":{"running":{}}}]}}


def objects(names,image,image_id,revision=1,blocked=False):
    pods=[pod(n,n+"-uid",image,image_id) for n in names]
    if blocked:
        pods.append(pod("bad","bad-uid",image,image_id,False,True))
    endpoints=[{"targetRef":{"name":x["metadata"]["name"],"uid":x["metadata"]["uid"]},
                "conditions":{"ready":x["metadata"]["name"]!="bad","terminating":False}} for x in pods]
    deploy={"metadata":{"generation":revision,"annotations":{"deployment.kubernetes.io/revision":str(revision)}},
            "spec":{"replicas":3,"strategy":{"rollingUpdate":{"maxSurge":1,"maxUnavailable":0}}},
            "status":{"availableReplicas":3,"observedGeneration":revision,"updatedReplicas":1 if blocked else 3}}
    return (deploy,{"items":pods},{"items":[{"endpoints":endpoints}]},
            {"metadata":{"uid":"service-uid"},"spec":{"type":"ClusterIP","clusterIP":"10.96.0.5"}},image)


def phase(names,image,ident,revision=1,blocked=False):
    return capture(*objects(names,image,ident,revision,blocked),blocked=blocked)


def valid_summary():
    names={"initial":(["a","b","c"],"r1","sha256:111",1,False),
           "recovered":(["a","b","d"],"r1","sha256:111",1,False),
           "updated":(["e","f","g"],"r2","sha256:222",2,False),
           "blocked":(["e","f","g"],"r2","sha256:222",3,True),
           "rolled_back":(["h","i","j"],"r1","sha256:111",4,False)}
    s={name:phase(*args) for name,args in names.items()}
    s["probes"]={name:{"release":"m5-r2" if name in ("updated","blocked") else "m5-r1",
            "pods":args[0],"samples":3,"per_pod":{n:1 for n in args[0]},"case_fingerprint":"same"} for name,args in names.items()}
    s.update(deleted_uid="c-uid",blocked_http={"pod":"bad","release":"m5-r2","liveness":200,"readiness_path":404},
             blocked_rollout_timed_out=True,same_snapshot_after_rollouts=True,
             traffic={"errors":0,"samples":20,"case_fingerprint":"same","success_by_release":{"m5-r1":10,"m5-r2":10},"success_by_pod":{"a":10,"g":10}},
             core={"status":"PASS","case_count":10,"live_llm_calls":0,"checks":{"payments_and_cdc_unchanged":True,"duplicate_cases":0,"review_required":10,"historical_evidence_unchanged":True,"repeated_trigger_unchanged":True,"read_only_api_verified":True,"citations_verified":True},"state_fingerprint":"state"})
    return s


def test_ready_capture_rejects_unready_endpoint_and_wrong_uid():
    d,p,e,s,image=objects(["a","b","c"],"r2","sha256:222",3,True)
    assert capture(d,p,e,s,image,blocked=True)["blocked_pod"]["name"]=="bad"
    x=copy.deepcopy(e)
    x["items"][0]["endpoints"][-1]["conditions"]["ready"]=True
    with pytest.raises(AssertionError):
        capture(d,p,x,s,image,blocked=True)
    x=copy.deepcopy(e)
    x["items"][0]["endpoints"][0]["targetRef"]["uid"]="stale"
    with pytest.raises(AssertionError):
        capture(d,p,x,s,image,blocked=True)


def test_gate_rejects_false_rollback_or_traffic_loss_or_state_mutation():
    assert final_gate(valid_summary())["status"]=="PASS"
    for key,field,value in [
        ("rolled_back","image_id","sha256:222"),
        ("traffic","errors",1),
        ("traffic","case_fingerprint","changed"),
        ("updated","service_uid","other"),
        ("core","status","FAIL"),
    ]:
        s=valid_summary()
        s[key][field]=value
        with pytest.raises(AssertionError):
            final_gate(s)
    s=valid_summary();s["same_snapshot_after_rollouts"]=False
    with pytest.raises(AssertionError):
        final_gate(s)


def test_route_probe_checks_every_pod_release_and_body(monkeypatch):
    sequence=iter([("m5-r1","a","f"),("m5-r1","b","f"),("m5-r1","c","f")])
    monkeypatch.setattr(m5_acceptance,"read_case",lambda *a:next(sequence))
    monkeypatch.setattr(m5_acceptance.time,"sleep",lambda *_:None)
    assert m5_acceptance.route_probe("http://service","id","m5-r1",["a","b","c"])["samples"]==3
    for release,pod_name,f in [("m5-r2","a","f"),("m5-r1","unready","f"),("m5-r1","a","other")]:
        monkeypatch.setattr(m5_acceptance,"read_case",lambda *a:(release,pod_name,f))
        with pytest.raises(AssertionError):
            m5_acceptance.route_probe("http://service","id","m5-r1",["a","b","c"],"f")


def test_case_api_liveness_is_not_database_readiness(monkeypatch):
    import psycopg
    from fastapi.testclient import TestClient
    from banking.investigation import api
    monkeypatch.setenv("BANKING_RELEASE","m5-r1")
    monkeypatch.setenv("POD_NAME","case-api-test")
    monkeypatch.setattr(api,"dsn",lambda *_:"")
    def fail(*a,**k):
        raise psycopg.OperationalError("unavailable")
    monkeypatch.setattr(psycopg,"connect",fail)
    client=TestClient(api.app)
    live=client.get("/live")
    assert live.status_code==200 and live.json()=={"status":"alive"}
    assert live.headers["X-Banking-Release"]=="m5-r1" and live.headers["X-Banking-Instance"]=="case-api-test"
    assert client.get("/health").status_code==503
    assert client.get("/not-ready-m5-drill").status_code==404


def test_manifests_have_safe_rollout_and_internal_services():
    yaml=pytest.importorskip("yaml")
    objects=[o for p in Path("k8s").glob("*.yaml") for o in yaml.safe_load_all(p.read_text())]
    by={(o["kind"],o["metadata"]["name"]):o for o in objects}
    assert len(by)==len(objects)
    deployments={name:o for (kind,name),o in by.items() if kind=="Deployment"}
    assert set(deployments)=={"source","target","broker","connect","api","qdrant","tools","consumer","agent-worker","case-api"}
    for name,dep in deployments.items():
        pod_spec=dep["spec"]["template"]["spec"]
        assert pod_spec["enableServiceLinks"] is False and pod_spec["automountServiceAccountToken"] is False
        assert dep["spec"]["selector"]["matchLabels"]==dep["spec"]["template"]["metadata"]["labels"]
        for volume in pod_spec.get("volumes",[]):
            if "persistentVolumeClaim" in volume:
                assert ("PersistentVolumeClaim",volume["persistentVolumeClaim"]["claimName"]) in by
    for (kind,name),obj in by.items():
        if kind=="Service":
            assert obj["spec"]["type"]=="ClusterIP"
            assert obj["spec"]["selector"]==deployments[name]["spec"]["selector"]["matchLabels"]
    d=deployments["case-api"]["spec"]
    assert d["replicas"]==3 and d["strategy"]["rollingUpdate"]=={"maxUnavailable":0,"maxSurge":1}
    c=d["template"]["spec"]["containers"][0]
    assert c["readinessProbe"]["httpGet"]["path"]=="/health"
    assert c["livenessProbe"]["httpGet"]["path"]==c["startupProbe"]["httpGet"]["path"]=="/live"
    assert c["image"].endswith("RUN_TAG-r1")
